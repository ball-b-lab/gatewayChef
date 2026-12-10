import unittest
from unittest import mock

from services import firmware as fw


class UploadRetryTest(unittest.TestCase):
    def test_502_is_retried_then_ok(self):
        calls = iter([fw.FirmwareError("Upload abgelehnt: HTTP 502 "), "hochgeladen"])

        def once(*a):
            v = next(calls)
            if isinstance(v, Exception):
                raise v
            return v
        slept = []
        with mock.patch.object(fw, "_upload_once", side_effect=once):
            self.assertEqual(fw.upload(None, "h", {}, sleep=slept.append), "hochgeladen")
        self.assertEqual(slept, [30])

    def test_other_errors_are_not_retried(self):
        with mock.patch.object(fw, "_upload_once", side_effect=fw.FirmwareError("Upload abgelehnt: Session ungueltig")):
            with self.assertRaises(fw.FirmwareError):
                fw.upload(None, "h", {}, sleep=lambda s: self.fail("no retry"))


if __name__ == "__main__":
    unittest.main()
