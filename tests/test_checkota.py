import gzip
import json
import unittest
from pathlib import Path
import checkota as c

GOOD = "https://android.googleapis.com/packages/ota-api/package/test.zip"


class ProbeTests(unittest.TestCase):
    def test_response(self):
        body = b"".join(c.field(5, c.field(1, k) + c.field(2, v)) for k, v in {
            "update_url": GOOD, "update_title": "HOT 70", "update_size": "664.94 MB"}.items())
        self.assertEqual(c.parse_response(body)["update_url"], GOOD)
        self.assertIsNone(c.parse_response(c.field(1, 1)))

    def test_bad_url(self):
        for url in ("https://android.googleapis.com.evil.test/packages/ota/x", "http://android.googleapis.com/packages/ota/x", "https://android.googleapis.com/other"):
            with self.assertRaises(ValueError):
                c.parse_response(c.field(5, c.field(1, "update_url") + c.field(2, url)))

    def test_malformed_wire(self):
        with self.assertRaises(ValueError):
            list(c.fields(b"\x2a\x7f"))

    def test_catalog_fingerprints(self):
        rows = json.loads(Path("configs/devices.json").read_text())["devices"]
        self.assertEqual(len({(r["codename"], r["region"]) for r in rows}), len(rows))
        for row in rows:
            c.fingerprint_parts(row["fingerprint"])
            msg = dict(c.fields(gzip.decompress(c.request_body(row["fingerprint"]))))
            self.assertEqual(msg[29], 1)
            self.assertEqual(dict(c.fields(dict(c.fields(msg[4]))[1]))[1].decode(), row["fingerprint"])
        self.assertTrue(any(r["codename"] == "X6895B" and r["region"] == "OP" for r in rows))

    def test_classification(self):
        self.assertEqual(c.classify_metadata({"pre-build-incremental": "1"}), "incremental")
        self.assertEqual(c.classify_metadata({"ota-type": "AB"}), "unknown")


if __name__ == "__main__":
    unittest.main()
