"""
Gateway setup pipeline: one gateway on the bench -> fully provisioned.

  1 Vorpruefung   adapters configured, gateway reachable, login, firmware
  2 Identitaet    EUI from gateway; VPN IP/key, serial, SIM, name from DB/args/Milesight
  3 Datenbank     write master data to gateway_inventory (IN_PROGRESS)
  4 Gateway       write config from profile (only differences), verify
  4b Flow         new gateway without our Node-RED flow: install the latest one over the LAN
  5 Netz          WireGuard up, Mobilfunk, Packet Forwarder -> LNS, VPN end-to-end
  6 Register      Milesight, ChirpStack, Webservice: find -> create -> find again
  7 Abschluss     all green -> DEPLOYED

Every step is idempotent: re-running on a finished gateway changes nothing
and reports ok. Without apply=True nothing is written anywhere.
"""
import re
import os

from services import gateway_config as gc
from services import nodered as nr
from services.setup import checks
from services.setup.model import (CHANGED, FAIL, OK, SKIPPED, WARN, WOULD_CHANGE, Gateway, SetupError,
                                  StepResult, is_valid_eui, normalize_eui)
from utils import gateway_lan
from utils.helpers import derive_wifi_ssid


class Pipeline:
    START_RETRIES = 12   # preflight: up to ~3 min for a gateway that is still booting (firmware update)
    def __init__(self, host, profile_name, inventory, registries, gateway_client=None, gateway_user="admin",
                 gateway_password="", wifi_key="", vpn_server_public_key="", vpn_proxy_url="", vpn_proxy_token="",
                 vpn_wait_secs=90, http=None, sleep=None, driveby_wait_secs=None, on_step=None):
        import requests
        import time
        self.host = host
        self.profile_name = profile_name or "auto"
        self.profile = None if self.profile_name == "auto" else gc.load_profile(self.profile_name)
        self.fw_allowed = False
        self.inventory = inventory
        self.registries = registries
        self.client = gateway_client or gc.UG65Client(host)
        self.user, self.password = gateway_user, gateway_password
        self.target_password = gateway_password   # ours; self.password becomes the one that works (maybe factory)
        self.wlan_follow = False   # WLAN mode: this PC is in the gateway's WLAN and must follow a rename
        self.wifi_key, self.vpn_server_public_key = wifi_key, vpn_server_public_key
        self.vpn_proxy_url, self.vpn_proxy_token, self.vpn_wait_secs = vpn_proxy_url, vpn_proxy_token, vpn_wait_secs
        self.http = http or requests
        self.sleep = sleep or time.sleep
        self.driveby_wait_secs = int(os.getenv("DRIVEBY_WAIT", "75")) if driveby_wait_secs is None else driveby_wait_secs
        self.results = []
        self.on_step = on_step  # called with each StepResult as soon as it is done (live progress)

    # ------------------------------------------------------------ helpers
    def say(self, msg):
        """Live progress line (station log) while a step is still running."""
        if self.on_step:
            print(f"       ... {msg}", flush=True)

    def _lns_address(self):
        for section in (self.profile or {}).get("sections", []):
            for serv in section.get("value", {}).get("servs", []):
                # cloud LNS = first enabled semtech target that is not local (Node-RED sits on 127.0.0.1)
                if (serv.get("serv_type") == "semtech" and serv.get("serv_enabled", True)
                        and serv.get("serv_addr") not in ("127.0.0.1", "localhost")):
                    return serv.get("serv_addr")
        return None

    def _device_vars(self, gw):
        v = gc.device_vars_from_inventory(gw.vpn_ip, gw.private_key, gw.eui, self.wifi_key, gw.wifi_ssid)
        v["vpn_server_public_key"] = self.vpn_server_public_key or gw.server_public_key
        return v

    # ------------------------------------------------------------ steps
    def step_preflight(self, gw, apply):
        r = StepResult("Vorpruefung", OK)
        for reg in self.registries:
            missing = reg.missing_config()
            required = getattr(reg, "required", False)
            r.checks.append((f"{reg.name} konfiguriert", True if not missing else (False if required else None),
                             "ok" if not missing else "fehlt: " + ", ".join(missing)
                             + (" (Pflicht: in /etc/gatewaychef/env eintragen)" if required else " (Schritt wird uebersprungen)")))
            if missing and required and apply:
                r.status = FAIL
            if not missing and hasattr(reg, "check_login"):
                ok_login, why = reg.check_login()
                r.checks.append((f"{reg.name} Anmeldung", ok_login, why + ("" if ok_login else
                                 " - auf der Station unter Webservice-Zugang eintragen und pruefen")))
                if not ok_login and apply:
                    r.status = FAIL
        try:
            self.inventory.get("0.0.0.0")
            r.checks.append((f"{self.inventory.name} erreichbar", True, "ok"))
        except SetupError as exc:
            r.checks.append((f"{self.inventory.name} erreichbar", False, str(exc)))
        info, exc, web = None, None, False
        for attempt in range(self.START_RETRIES):
            try:
                info, exc = checks.device_info(self.host, http=self.http), None
                break
            except Exception as e:  # noqa: BLE001
                exc = e
            web = gateway_lan.web_answers(self.host, http=self.http)
            if web:
                break   # web UI up: Node-RED off / our flow not installed yet (factory gateways answer 502 there)
            # right after a firmware reboot nginx/Node-RED answer 502/503 or nothing for a while
            if attempt < self.START_RETRIES - 1:
                self.say(f"Gateway startet noch ({str(exc)[:40]}) ... warte 15 s ({attempt + 1}/{self.START_RETRIES})")
                self.sleep(15)
        if exc is None:
            r.checks.append(("Gateway erreichbar (LAN)", True, self.host))
            self.flow_missing = False
        else:
            if not web:
                r.checks.append(("Gateway erreichbar (LAN)", False, str(exc)[:120]))
                r.status = FAIL
                return r, None
            # new gateway: web UI answers, our Node-RED flow is not there yet (installed in step "Drive-by-Flow")
            info, self.flow_missing = None, True
            r.checks.append(("Gateway erreichbar (LAN)", True, f"{self.host} (Weboberflaeche, noch ohne Drive-by-Flow)"))
        passwords = [p for p in [self.password] + [x for x in gateway_lan.gateway_passwords() if x != self.password] if p]
        if not passwords:
            r.checks.append(("Gateway-Login", False, "GATEWAY_PASSWORD fehlt"))
            r.status = FAIL
            return r, info
        last_err = None
        for i, pw in enumerate(passwords):
            try:
                self.client.login(self.user, pw)
                self.client.get("yruo_wifi", "yruo_wifi")   # also fills firmware/model
                self.password = pw   # Node-RED on the gateway uses the same login
                r.checks.append(("Gateway-Login", True, self.user + ("" if pw == passwords[0] else " (Werkspasswort)" if pw == os.getenv("GATEWAY_FACTORY_PASSWORD", "password") else " (altes Passwort, wird ersetzt)")))
                last_err = None
                break
            except gc.GatewayConfigError as exc:
                last_err = exc
        if last_err is not None:
            r.checks.append(("Gateway-Login", False, str(last_err)))
            r.status = FAIL
            return r, info
        if self.profile is None:
            self.profile = gc.load_profile(gc.profile_for_firmware(self.client.firmware))
        compat = gc.firmware_compat(self.client, self.profile)
        self.fw_allowed = compat["allowed"]
        fw, pfw = self.client.firmware, self.profile.get("firmware")
        if compat["status"] == "exact":
            r.checks.append(("Firmware freigegeben", True, f"{fw} (Profil {pfw})"))
        elif compat["allowed"]:
            r.checks.append(("Firmware freigegeben", None,
                             f"{fw} ohne eigenes Profil, Schnittstelle wie {pfw}: Profil wird verwendet"))
            for d in compat["deltas"]:
                r.checks.append(("  Delta", None, d))
            r.status = WARN
        else:
            why = "FIRMWARE_POLICY=strict" if compat["status"] == "compatible" else "Schnittstelle geaendert"
            r.checks.append(("Firmware freigegeben", False, f"{fw}, Profil {pfw}: {why}"))
            for d in compat["deltas"]:
                r.checks.append(("  Delta", False if compat["status"] == "incompatible" else None, d))
            r.status = FAIL
        if any(ok is False for _, ok, _ in r.checks):
            r.status = FAIL
        gw.model, gw.firmware = self.client.model, self.client.firmware
        return r, info

    def step_identity(self, gw, info, apply, allocate_new=False):
        r = StepResult("Identitaet", OK)
        device = (info or {}).get("device") or {}
        gw.mac = device.get("mac")
        gw.eui = normalize_eui(device.get("eui") or gw.eui)
        if not is_valid_eui(gw.eui):   # no flow yet: EUI from the packet forwarder config
            conf = self.client.get("yruo_loragw", "general_conf")
            gw.eui = normalize_eui(((conf[0] if conf else {}).get("value") or {}).get("gateway_id") or gw.eui)
        r.checks.append(("EUI gueltig", is_valid_eui(gw.eui), gw.eui))
        if not is_valid_eui(gw.eui):
            r.status = FAIL
            return r

        by_eui = self.inventory.find_by_eui(gw.eui)
        if not gw.vpn_ip and by_eui:
            gw.vpn_ip = by_eui["vpn_ip"]
            r.checks.append(("VPN-IP aus DB (per EUI)", True, gw.vpn_ip))
        if not gw.vpn_ip and allocate_new:
            if apply:
                free = self.inventory.reserve(gw.eui)
                r.checks.append(("VPN-IP reserviert (atomar)", True, free["vpn_ip"]))
            else:
                free = self.inventory.next_free()
                r.checks.append(("Freie VPN-IP aus Pool (Vorschau, nicht reserviert)", True, free["vpn_ip"]))
            gw.vpn_ip = free["vpn_ip"]
        if not gw.vpn_ip:
            r.checks.append(("VPN-IP bekannt", False, "weder --vpn-ip noch DB-Eintrag zur EUI (--new fuer freie IP)"))
            r.status = FAIL
            return r
        if by_eui and by_eui["vpn_ip"] != gw.vpn_ip:
            r.checks.append(("EUI nicht doppelt vergeben", False, f"EUI steht in DB schon bei {by_eui['vpn_ip']}"))
            r.status = FAIL
            return r

        record = self.inventory.get(gw.vpn_ip)
        if not record:
            r.checks.append(("DB-Eintrag zur VPN-IP", False, f"{gw.vpn_ip} nicht in gateway_inventory"))
            r.status = FAIL
            return r
        rec_eui = normalize_eui(record.get("eui"))
        if rec_eui and rec_eui != gw.eui:
            r.checks.append(("VPN-IP frei fuer dieses Geraet", False, f"{gw.vpn_ip} gehoert in DB zu EUI {rec_eui}"))
            r.status = FAIL
            return r
        gw.private_key = record.get("private_key")
        r.checks.append(("WireGuard-Key in DB", bool(gw.private_key), "vorhanden" if gw.private_key else "fehlt"))
        gw.server_public_key = record.get("server_public_key")
        if self.vpn_server_public_key and gw.server_public_key and self.vpn_server_public_key != gw.server_public_key:
            r.checks.append(("VPN-Server-Key", False, ".env und Cloud liefern verschiedene Server-Keys"))
            r.status = FAIL
            return r
        key_src = "Cloud" if gw.server_public_key else (".env" if self.vpn_server_public_key else None)
        r.checks.append(("VPN-Server-Key", bool(key_src) or None, f"aus {key_src}" if key_src else "fehlt (Cloud: VPN_SERVER_PUBLIC_KEY setzen)"))
        gw.serial_number = gw.serial_number or record.get("serial_number")
        if not gw.client_id:   # with a customer given, an empty name means: our standard name (below)
            gw.name = gw.name or record.get("gateway_name")
        gw.sim_iccid = gw.sim_iccid or record.get("sim_iccid")
        # new ICCIDs have no public SIM id: the card's database id stands in (as in the old tool)
        gw.sim_id = gw.sim_id or record.get("sim_id") or record.get("sim_card_id")
        gw.sim_vendor_id = gw.sim_vendor_id or record.get("sim_vendor_id")
        if gw.sim_vendor_id not in (None, "") and not str(gw.sim_vendor_id).strip().isdigit():
            r.checks.append(("SIM-Anbieter", False, f"'{gw.sim_vendor_id}' ist keine Anbieter-Nummer: in der Liste auswaehlen"))
            r.status = FAIL
            return r
        gw.wifi_ssid = derive_wifi_ssid(gw.vpn_ip)
        gw.lns_address = self._lns_address()

        if not gw.serial_number:   # the gateway knows its own serial (web UI: Status > Summary)
            try:
                summary = self.client.get("yruo_status", "summary")
                sn = ((summary[0].get("value") or summary[0]) if summary else {}).get("sn")
            except Exception:  # noqa: BLE001 - older firmware or busy: try Milesight below
                sn = None
            if sn:
                gw.serial_number = str(sn).strip()
                r.checks.append(("Seriennummer vom Gateway", True, gw.serial_number))
        if not gw.serial_number:
            for reg in self.registries:
                if reg.name == "milesight" and not reg.missing_config():
                    try:
                        found = reg.find(gw)
                    except SetupError:
                        found = None
                    if found and found.get("sn"):
                        gw.serial_number = found["sn"]
                        r.checks.append(("Seriennummer aus Milesight", True, gw.serial_number))
        suffix = ".".join(gw.vpn_ip.split(".")[-2:])
        if not gw.name or gw.name == suffix:   # bare "1.162" from an earlier run without customer: rename too
            client = " - ".join(p for p in (gw.client_id, gw.client_name) if p) or "LAGER GW"
            gw.name = f"{suffix} {client}"
        elif not re.match(r"^\d+\.\d+ ", gw.name):   # our pattern always starts with the VPN suffix
            gw.name = f"{suffix} {gw.name}"
        r.checks.append(("Seriennummer", bool(gw.serial_number), gw.serial_number or "fehlt (--serial)"))
        r.checks.append(("SIM ICCID", bool(gw.sim_iccid), gw.sim_iccid or "fehlt (--iccid)"))
        r.checks.append(("Name", bool(gw.name), gw.name))
        if not gw.private_key:
            r.status = FAIL
        elif not (gw.serial_number and gw.sim_iccid):
            r.status = WARN
        return r

    def step_database(self, gw, apply):
        r = StepResult("Datenbank", OK)
        record = self.inventory.get(gw.vpn_ip) or {}
        want = {"eui": gw.eui, "serial_number": gw.serial_number, "gateway_name": gw.name,
                "wifi_ssid": gw.wifi_ssid, "sim_iccid": gw.sim_iccid}
        diff = {k: (record.get(k), v) for k, v in want.items()
                if v and str(record.get(k) or "").upper() != str(v).upper()}
        if diff and gw.sim_iccid and record.get("sim_iccid") != gw.sim_iccid and not gw.sim_vendor_id:
            r.checks.append(("SIM-Vendor bekannt", False, "neue ICCID braucht --sim-vendor-id"))
            r.status = FAIL
            return r
        for k, (have, want_v) in diff.items():
            r.checks.append((f"{k}", None, f"{have!r} -> {want_v!r}"))
        if not diff:
            r.detail = "Stammdaten aktuell"
            return r
        if not apply:
            r.status = WOULD_CHANGE
            return r
        result = self.inventory.save(gw) or {}
        gw.sim_id = gw.sim_id or result.get("sim_id") or result.get("sim_card_id")
        r.status, r.detail = CHANGED, "gateway_inventory aktualisiert (IN_PROGRESS)"
        return r

    def step_gateway_config(self, gw, apply, force_firmware=False, reboot=False):
        r = StepResult("Gateway-Konfiguration", OK)
        if self.target_password and self.password != self.target_password:
            # still the factory password: our flow and the fleet log in with ours, so set it first
            if not apply:
                r.checks.append(("Admin-Passwort", None, "Werkspasswort -> unser Passwort"))
            else:
                self.say("Admin-Passwort setzen (Werkspasswort -> unser Passwort)")
                try:
                    self.client.change_password(self.password, self.target_password)
                except gc.GatewayConfigError as exc:
                    # no answer in time or 502/503 while its web service restarts: our login decides
                    if not any(t in str(exc) for t in ("nicht erreichbar", "HTTP 502", "HTTP 503")):
                        raise
                    self.say(f"Gateway startet Weboberflaeche neu ({str(exc)[-40:]}), pruefe Anmeldung ...")
                    self.sleep(15)
                try:
                    self.client.login(self.user, self.target_password)
                except gc.GatewayConfigError:
                    # change did not go through: once more with the factory password
                    self.sleep(15)
                    self.client.login(self.user, self.password)
                    self.client.change_password(self.password, self.target_password)
                    self.sleep(10)
                    self.client.login(self.user, self.target_password)
                self.password = self.target_password
                r.checks.append(("Admin-Passwort", True, "auf unser Passwort gesetzt"))
        dv = self._device_vars(gw)
        plan = gc.plan(self.client, self.profile, dv, skip_missing=not apply)
        for ch in plan["changes"]:
            for key, (have, want) in ch.fields.items():
                r.checks.append((f"{ch.label}.{key}", None, f"{gc._mask(key, have)!r} -> {gc._mask(key, want)!r}"))
            for op in ch.peers:
                r.checks.append((f"{ch.label}.peer {op.get('name')}", None, "anlegen" if op["action"] == 1 else "aendern"))
        for item in plan["skipped"]:
            r.checks.append((item, None, "nicht geprueft (Wert fehlt)"))
        pw_pending = not apply and any(c[0] == "Admin-Passwort" for c in r.checks)
        if not plan["changes"] and not pw_pending:
            r.detail = "entspricht Profil"
            if any(c[0] == "Admin-Passwort" and c[1] for c in r.checks):
                r.status, r.detail = CHANGED, "Admin-Passwort gesetzt, sonst entspricht Profil"
            if plan["skipped"]:
                r.status = WARN
            return r
        if not apply:
            r.status = WOULD_CHANGE
            return r
        self.say("schreibe: " + ", ".join(ch.label for ch in plan["changes"]) + " (kann je Bereich bis 60 s dauern)")
        gc.execute(self.client, plan, force_firmware=force_firmware or self.fw_allowed)
        wlan = next((ch for ch in plan["changes"] if ch.label == "WLAN"), None)
        if self.wlan_follow and wlan and ({"ssid", "key"} & set(wlan.fields)):
            from utils import wlan_follow
            self.say(f"Gateway-WLAN heisst jetzt {gw.wifi_ssid}: PC wechselt mit")
            ok, info = wlan_follow.follow(gw.wifi_ssid, self.wifi_key, self.host, say=self.say, sleep=self.sleep)
            r.checks.append(("PC folgt Gateway-WLAN", ok, info))
            if not ok:
                r.status, r.detail = FAIL, info
                return r
            self.client.login(self.user, self.password)
        self.say("zuruecklesen und vergleichen")
        verify = self._read_back(dv)
        if verify["changes"]:
            r.status, r.detail = FAIL, "nach dem Schreiben weichen Werte ab: " + ", ".join(c.label for c in verify["changes"])
            return r
        r.status, r.detail = CHANGED, f"{len(plan['changes'])} Bereich(e) geschrieben, zurueckgelesen ok"
        if reboot:
            self.client.reboot()
            r.detail += ", Neustart ausgeloest"
        return r

    def _read_back(self, dv, tries=18):
        """After apply the gateway restarts services (web server answers 503, session may be gone):
        log in again and read until it answers, up to ~90 s."""
        for i in range(tries):
            try:
                return gc.plan(self.client, self.profile, dv)
            except gc.GatewayConfigError:
                if i == tries - 1:
                    raise
                self.say(f"Gateway startet Dienste neu, warte ... ({i + 1}/{tries})")
                self.sleep(5)
                try:
                    self.client.login(self.user, self.password)
                except gc.GatewayConfigError:
                    pass

    def step_flow(self, gw, apply):
        """New gateway: install our Node-RED flow (Drive-by, device-info, health) over the LAN."""
        r = StepResult("Drive-by-Flow", OK)
        try:
            checks.device_info(self.host, http=self.http, tries=1)
            r.detail = "vorhanden"
            return r
        except Exception:  # noqa: BLE001
            pass
        bundles = nr.load_bundles()
        version = nr.latest_version(bundles)
        if not apply:
            r.status, r.detail = WOULD_CHANGE, f"fehlt, wuerde Flow {version} installieren"
            return r

        def post_check():
            for _ in range(12):
                try:
                    checks.device_info(self.host, http=self.http, tries=1)
                    return True, "device-info antwortet"
                except Exception:  # noqa: BLE001
                    self.sleep(5)
            return False, "device-info antwortet nach dem Deploy nicht"
        client = nr.NodeRedClient(self.host, os.getenv("NODERED_USER", self.user),
                                  self.password or os.getenv("NODERED_PASSWORD"))  # the login that worked (ours or factory)
        try:
            self.say(f"installiere Flow {version} und warte auf Node-RED")
            out = nr.update(client, bundles[version], post_check, sleep=self.sleep)
        except nr.NodeRedError as exc:
            r.status, r.detail = FAIL, f"Node-RED: {exc} (in der Weboberflaeche unter App > Node-RED aktiviert?)"
            return r
        ok = out.get("result") in ("updated", "unchanged", "ok")
        r.status = CHANGED if ok else FAIL
        r.detail = f"Flow {version} installiert" if ok else f"Installation fehlgeschlagen: {out.get('detail')}"
        return r

    def step_network(self, gw, apply):
        r = StepResult("Netz & VPN", OK)
        last = None
        for _ in range(12 if apply else 1):   # Node-RED is still starting right after the flow deploy: up to ~2 min
            try:
                info = checks.device_info(self.host, http=self.http, timeout=15)
                lora = checks.lora_info(self.host, http=self.http, timeout=15)
                last = None
                break
            except Exception as exc:  # noqa: BLE001
                last = exc
                self.say(f"Gateway/Node-RED antwortet noch nicht, warte ... ({_ + 1}/{12 if apply else 1})")
                self.sleep(10)
        try:
            if last:
                raise last
        except Exception as exc:  # noqa: BLE001
            r.status, r.detail = FAIL, f"Gateway antwortet nicht: {exc}"
            if not apply:   # dry run: VPN and flow only exist after the setup
                r.status, r.detail = WOULD_CHANGE, "wird nach dem Einrichten geprueft (Flow/VPN noch nicht eingerichtet)"
            return r
        wg_ok, wg_info = checks.check_wireguard_up(info, gw.vpn_ip)
        r.checks.append(("WireGuard-Tunnel am Gateway", wg_ok, wg_info))
        cell_ok, cell_info = checks.check_cellular(info)
        r.checks.append(("Mobilfunk", cell_ok, cell_info))
        lns_ok, lns_info = checks.check_lns_connected(lora, gw.lns_address)
        r.checks.append(("LNS-Verbindung", lns_ok, lns_info))
        health_ok, health_info = checks.check_lora_health(self.host, http=self.http)
        r.checks.append(("Node-RED LoRa-Health", health_ok, health_info))
        self.say(f"VPN Ende-zu-Ende: {gw.vpn_ip} ueber die Cloud (kann bis {self.vpn_wait_secs} s dauern)")
        vpn_ok, vpn_info = checks.check_vpn_reachable(
            gw.vpn_ip, gw.eui, self.vpn_proxy_url, self.vpn_proxy_token,
            wait_secs=self.vpn_wait_secs if wg_ok else 0, http=self.http, sleep=self.sleep)
        r.checks.append(("VPN-Zugriff Ende-zu-Ende", vpn_ok, vpn_info))
        db_ok, db_info = checks.check_driveby(self.host, wait_secs=self.driveby_wait_secs, http=self.http,
                                              sleep=self.sleep)
        r.checks.append(("Drive-by-Datenweg (Log -> Node-RED)", db_ok, db_info))
        if not (wg_ok and vpn_ok and lns_ok) or db_ok is False:
            r.status = FAIL
            if not apply and not wg_ok:   # dry run, tunnel not set up yet: checked after the setup
                r.status, r.detail = WOULD_CHANGE, "wird nach dem Einrichten geprueft"
        elif not (cell_ok and health_ok and db_ok):
            r.status = WARN
        return r

    def step_registry(self, reg, gw, apply):
        r = StepResult(f"Register: {reg.name}", OK)
        missing = reg.missing_config()
        if missing:
            if getattr(reg, "required", False):   # LNS: without it the gateway never shows up as online
                r.status, r.detail = FAIL, "Pflicht, aber nicht konfiguriert: " + ", ".join(missing)
            else:
                r.status, r.detail = SKIPPED, "nicht konfiguriert: " + ", ".join(missing)
            return r
        found = reg.find(gw)
        if found:
            r.detail = "Eintrag vorhanden"
            return r
        lacking = [f for f in reg.required_fields() if not getattr(gw, f)]
        if "client_id" in lacking:
            # set up without a customer: the gateway is fully configured, the registry entry
            # follows when it is assigned (gateway page: Name / Kunde). Stays IN_PROGRESS until then.
            r.status, r.detail = SKIPPED, "ohne Kunde: Eintrag folgt bei der Kundenzuordnung"
            return r
        if lacking:
            r.status, r.detail = FAIL, "fehlende Angaben: " + ", ".join(lacking)
            return r
        r.checks.append(("anlegen", None, str(reg.describe_create(gw))[:300]))
        if not apply:
            r.status = WOULD_CHANGE
            return r
        reg.create(gw)
        for _ in range(3):
            if reg.find(gw):
                r.status, r.detail = CHANGED, "angelegt und bestaetigt"
                return r
            self.sleep(2)
        r.status, r.detail = WARN, "angelegt, Bestaetigung steht noch aus"
        return r

    def step_finish(self, gw, apply):
        r = StepResult("Abschluss", OK)
        blocking = [x.step for x in self.results if x.status in (FAIL, WOULD_CHANGE, SKIPPED)]
        if blocking:
            r.status, r.detail = SKIPPED, "nicht DEPLOYED, offen: " + ", ".join(blocking)
            return r
        record = self.inventory.get(gw.vpn_ip) or {}
        if record.get("status_overall") == "DEPLOYED":
            r.detail = "bereits DEPLOYED"
            return r
        if not apply:
            r.status = WOULD_CHANGE
            return r
        self.inventory.mark_deployed(gw.vpn_ip)
        r.status, r.detail = CHANGED, "Status DEPLOYED"
        return r

    # ------------------------------------------------------------ run
    def run(self, gw, apply=False, allocate_new=False, force_firmware=False, reboot=False, only_check=False):
        def add(result):
            self.results.append(result)
            if self.on_step:
                self.on_step(result)
            return result

        fw_pending = False
        if not only_check:
            from services.setup.firmware_step import step_firmware
            self.say("Firmware pruefen")
            fw_result = step_firmware(self, apply)
            if fw_result and add(fw_result).failed:
                return self.results
            # dry run: the firmware step would raise the firmware first, the real run then uses its profile
            fw_pending = bool(fw_result and fw_result.status == WOULD_CHANGE)
        self.say("Vorpruefung: Gateway, Login, Profil")
        pre, info = self.step_preflight(gw, apply)
        only_fw = pre.checks and all(ok is not False for label, ok, _ in pre.checks
                                     if label not in ("Firmware freigegeben", "  Delta"))
        if pre.failed and fw_pending and only_fw:
            pre.status = WOULD_CHANGE
            pre.detail = "Profil passt erst nach dem Firmware-Update (läuft beim Einrichten zuerst)"
        if add(pre).failed and not ((force_firmware or fw_pending) and only_fw):
            return self.results
        try:
            self.say("Identitaet: EUI, VPN-IP, Seriennummer")
            if add(self.step_identity(gw, info, apply and not only_check, allocate_new)).failed:
                return self.results
            if not only_check:
                if add(self.step_database(gw, apply)).failed:
                    return self.results
            self.say("Gateway-Konfiguration lesen und abgleichen")
            if add(self.step_gateway_config(gw, apply and not only_check, force_firmware, reboot)).failed:
                return self.results
            if reboot and apply:
                self.sleep(90)
            self.say("Drive-by-Flow pruefen")
            if not only_check and add(self.step_flow(gw, apply)).failed:
                return self.results
            self.say("Netz & VPN pruefen (Gateway, LNS, VPN Ende-zu-Ende)")
            add(self.step_network(gw, apply))
            for reg in self.registries:
                try:
                    add(self.step_registry(reg, gw, apply and not only_check))
                except SetupError as exc:
                    add(StepResult(f"Register: {reg.name}", FAIL, str(exc)))
            if not only_check:
                add(self.step_finish(gw, apply))
        except (SetupError, gc.GatewayConfigError) as exc:
            add(StepResult("Abbruch", FAIL, str(exc)))
        return self.results


CORE_STEPS = ("Firmware", "Vorpruefung", "Datenbank", "Gateway-Konfiguration", "Drive-by-Flow")


def verdict(results, gw, applied=True):
    """Plain answer for the person at the bench: (1) is the gateway current, (2) customer or LAGER."""
    by = {r.step: r for r in results}
    fail = [r.step for r in results if r.status == FAIL]
    open_ = [s for s in CORE_STEPS if s in by and by[s].status not in (OK, CHANGED, WARN)]
    missing = [s for s in CORE_STEPS if s not in by and s != "Firmware"]   # firmware step can be switched off
    if not applied:
        current = {"ok": None, "text": "Dry-Run / Pruefung: nichts geschrieben"}
    elif fail or open_ or missing:
        current = {"ok": False, "text": "NICHT fertig: " + ", ".join(dict.fromkeys(fail + open_ + missing))}
    else:
        import re
        fw = re.findall(r"\d+\.\d+\.\d+\.\d+(?:-r\d+)?", (by["Firmware"].detail if "Firmware" in by else "") or "")
        current = {"ok": True, "text": "Gateway auf dem aktuellen Stand" + (f" (Firmware {fw[-1]})" if fw else "")}
    client = " - ".join(p for p in (gw.client_id, gw.client_name) if p)
    customer = ({"ok": True, "text": f"Fuer Kunde konfiguriert: {client}"} if client else
                {"ok": None, "text": "LAGER: noch keinem Kunden zugeordnet"})
    return {"current": current, "customer": customer}


SYMBOL = {OK: "OK  ", CHANGED: "NEU ", WOULD_CHANGE: "DIFF", SKIPPED: "--  ", WARN: "WARN", FAIL: "FEHL"}


def format_results(results, gw=None):
    lines = []
    for res in results:
        lines.append(f"[{SYMBOL[res.status]}] {res.step}" + (f": {res.detail}" if res.detail else ""))
        for label, ok, info in res.checks:
            mark = "  ." if ok is None else ("  +" if ok else "  !")
            lines.append(f"     {mark} {label}: {info}")
    if gw:
        lines.append(f"\nGateway: EUI {gw.eui} · VPN {gw.vpn_ip} · SN {gw.serial_number} · {gw.name}")
    return "\n".join(lines)


def exit_code(results):
    if any(r.status == FAIL for r in results):
        return 2
    if any(r.status == WOULD_CHANGE for r in results):
        return 1
    return 0


def from_env(host, profile_name, **kw):
    from services.setup.factory import build_inventory, build_registries
    return Pipeline(
        host, profile_name, build_inventory(), build_registries(),
        gateway_user=os.getenv("GATEWAY_USER", "admin"), gateway_password=os.getenv("GATEWAY_PASSWORD", ""),
        wifi_key=os.getenv("GATEWAY_WIFI_KEY", ""), vpn_server_public_key=os.getenv("VPN_SERVER_PUBLIC_KEY", ""),
        vpn_proxy_url=os.getenv("VPN_PING_PROVIDER_URL", ""), vpn_proxy_token=os.getenv("VPN_PING_SERVICE_TOKEN", ""),
        **kw)
