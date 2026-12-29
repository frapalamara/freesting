"""python -m unittest"""
import http.client
import threading
import unittest
from unittest import mock

import server


class Prove(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Richiesta)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, percorso, **testate):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        c.request("GET", percorso, headers=testate)
        r = c.getresponse()
        corpo = r.read()
        c.close()
        return r, corpo

    def test_intervalli(self):
        f = server.intervallo
        self.assertIsNone(f(None, 100))
        self.assertEqual(f("bytes=0-", 100), (0, 99))
        self.assertEqual(f("bytes=10-500", 100), (10, 99))
        self.assertEqual(f("bytes=-10", 100), (90, 99))
        for fuori in ("bytes=100-", "bytes=5-2", "bytes=-0"):
            with self.assertRaises(ValueError):
                f(fuori, 100)

    def test_video_a_pezzi(self):
        _, intero = self.get("/prova.mp4")
        r, pezzo = self.get("/prova.mp4", Range="bytes=100-199")
        self.assertEqual((r.status, pezzo), (206, intero[100:200]))
        self.assertEqual(r.getheader("Content-Range"), "bytes 100-199/%d" % len(intero))
        self.assertEqual(self.get("/prova.mp4", Range="bytes=999999999-")[0].status, 416)

    def test_id_non_validi(self):
        for p in ("/file/../../etc/passwd", "/file/..%2f..%2fetc.mp4", "/video/--exec=xxxxx", "/video/abc"):
            self.assertEqual(self.get(p)[0].status, 404, p)

    def test_testo_esterno_neutralizzato(self):
        video = [{"id": "a" * 11, "title": "<script>x</script>", "channel": "<b>", "duration": 61}]
        with mock.patch.object(server, "cerca", return_value=video):
            corpo = self.get("/youtube?q=%22%3E%3Cscript%3E")[1].decode()
        self.assertNotIn("<script>", corpo)
        self.assertIn("1:01", corpo)

    def test_lettore_adatto_al_browser(self):
        vecchia = "Mozilla/5.0 (SmartHub; SMART-TV; U; Linux/SmartTV) AppleWebKit/531.2+ (KHTML, like Gecko) WebBrowser/1.0"
        self.assertIn(b"lettore.swf", self.get("/prova", **{"User-Agent": vecchia})[1])
        self.assertIn(b"<video", self.get("/prova")[1])
        self.assertEqual(self.get("/lettore.swf")[0].status, 200)

    def post(self, percorso, corpo, **testate):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        c.request("POST", percorso, corpo, testate)
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def test_comandi_tv(self):
        with mock.patch.object(server, "trasmetti") as trasmetti:
            self.assertEqual(self.post("/tv/trasmetti", "vid=abcdefghij-").getheader("Location"), "/tv")
            trasmetti.assert_called_once_with("abcdefghij-", False)
            self.assertEqual(self.post("/tv/trasmetti", "vid=../../etc").status, 400)
            self.assertEqual(self.post("/tv/trasmetti", "vid=abcdefghij-", Origin="http://altrosito.it").status, 403)
            trasmetti.assert_called_once()

    def test_link_incollato(self):
        for link in ("https://youtu.be/abcdefghij-?si=x", "https://www.youtube.com/watch?app=m%26v=abcdefghij-",
                     "https://youtube.com/shorts/abcdefghij-"):
            self.assertEqual(self.get("/youtube?q=" + link)[0].getheader("Location"), "/video/abcdefghij-", link)

    def test_solo_rete_locale(self):
        with mock.patch.object(server.ipaddress, "ip_address") as ip:
            ip.return_value.is_private = False
            self.assertEqual(self.get("/")[0].status, 403)


if __name__ == "__main__":
    unittest.main()
