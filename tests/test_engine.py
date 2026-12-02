"""Tests du moteur de téléchargement contre un vrai serveur HTTP local.

Lancer : python3 -m unittest discover -s tests -v   (depuis la racine du projet)
"""

import base64
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import ssl
import stat
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import quote
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixture_server as fx  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="pdm-test-", dir=os.environ.get("PDM_TEST_TMP")))
os.environ["PDM_DATA_DIR"] = str(TMP / "data")

from pdm_engine import aria2, checksum, daemon, finish, httpdl, metalink, paths, rpc, stream, torrent, util  # noqa: E402,E501
from pdm_engine.config import Config  # noqa: E402
from pdm_engine import engine as engine_mod  # noqa: E402
from pdm_engine.engine import Engine, _mirrors, in_window  # noqa: E402
from pdm_engine.host import fit_for_chrome  # noqa: E402
from pdm_engine.hosts import FORGET_AFTER, PEAK_WINDOW, RAISE_EVERY, Hosts  # noqa: E402
from pdm_engine.limiter import Limiter  # noqa: E402
from pdm_engine.tools import Tools  # noqa: E402


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class EngineTest(unittest.TestCase):
    TLS = False  # EngineTlsTest : les mêmes, en HTTPS

    @classmethod
    def setUpClass(cls):
        tls = None
        if cls.TLS:
            ca, *tls = fx.tls_files(TMP)
            httpdl.TLS.load_verify_locations(ca)  # en plus des autorités du système
        cls.server = fx.start(tls=tls)
        cls.base = f"{cls.server.scheme}://127.0.0.1:{cls.server.server_port}"
        cls.other = cls.base.replace("127.0.0.1", "localhost")  # un autre site, sur le même serveur
        cls.hashes = {
            "big.bin": fx.make_file("big.bin", 24 * 1024 * 1024),
            "small.zip": fx.make_file("small.zip", 900 * 1024),
            "mid.bin": fx.make_file("mid.bin", 6 * 1024 * 1024),
        }

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(self.root / "data")
        (self.root / "data").mkdir()
        self.downloads = self.root / "dl"
        self.config = Config(self.root / "data" / "config.json")
        self.config.update({"downloadDir": str(self.downloads), "notify": False})
        self.events = []
        self.engine = self._engine()

    def _engine(self):
        tools = Tools(self.config)
        tools.ready.set()
        engine = Engine(self.config, tools, self.events.append)
        engine.start()
        return engine

    def wait(self, job_id, statuses, timeout=30, engine=None):
        engine = engine or self.engine
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = engine.jobs.get(job_id)
            if job and job.status in statuses and job_id not in engine.runners:
                return job
            time.sleep(0.05)
        self.fail(f"délai dépassé, état : {engine.jobs.get(job_id).status if job_id in engine.jobs else '?'}")

    def add(self, path, **extra):
        return self.engine.add(dict({"url": self.base + path}, **extra), probe=extra.pop("probe", False))

    # ─── Cas nominaux ──────────────────────────────────────────────────────

    def test_multi_connection_is_faster_and_exact(self):
        start = time.time()
        job = self.add("/range/big.bin")
        seen = 0
        while job.status != "completed" and time.time() - start < 30:
            seen = max(seen, job.connections)
            time.sleep(0.1)
        job = self.wait(job.id, {"completed"})
        elapsed = time.time() - start
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        self.assertGreaterEqual(seen, 6, "plusieurs connexions en parallèle")
        # 24 Mo à 2 Mo/s par connexion : 12 s seul, ~1,5 s à 8.
        self.assertLess(elapsed, 5, f"trop lent : {elapsed:.1f} s")
        self.assertEqual(Path(job.path).parent, self.downloads / "Generique")
        self.assertFalse(Path(job.path + ".pdm").exists())

    def test_pause_then_resume(self):
        job = self.add("/range/big.bin")
        time.sleep(0.8)
        self.engine.pause(job.id)
        job = self.wait(job.id, {"paused"})
        done_at_pause = job.downloaded
        self.assertTrue(0 < done_at_pause < 24 * 1024 * 1024)
        self.assertTrue(Path(job.path + ".pdm").exists())
        fx.LOG.clear()
        self.engine.resume(job.id)
        job = self.wait(job.id, {"completed"})
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        # La reprise ne redemande pas ce qui était déjà téléchargé.
        starts = [int(r.split("=")[1].split("-")[0]) for p, r, _ in fx.LOG if p == "/range/big.bin" and r]
        self.assertNotIn(0, starts)

    def test_resume_after_daemon_restart(self):
        job = self.add("/range/big.bin")
        time.sleep(0.8)
        self.engine.pause(job.id)
        self.wait(job.id, {"paused"})
        self.engine.save()
        # Un nouveau moteur relit jobs.json, comme après un redémarrage du démon.
        second = self._engine()
        second.resume(job.id)
        done = self.wait(job.id, {"completed"}, engine=second)
        self.assertEqual(sha(done.path), self.hashes["big.bin"])

    def test_server_without_range_uses_one_connection(self):
        job = self.add("/norange/mid.bin")
        job = self.wait(job.id, {"completed"})
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertFalse(job.resumable)

    def test_unknown_size(self):
        job = self.add("/chunked/small.zip")
        job = self.wait(job.id, {"completed"})
        self.assertEqual(sha(job.path), self.hashes["small.zip"])
        self.assertEqual(job.size, 900 * 1024)
        self.assertEqual(Path(job.path).parent.name, "Archives")

    def test_connection_drops_are_retried(self):
        job = self.add("/flaky/mid.bin")
        job = self.wait(job.id, {"completed"}, timeout=60)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])

    def test_a_lagging_connection_does_not_hold_up_the_end(self):
        # La connexion de la sonde (début du fichier) tombe sur une route à 64 Ko/s : son
        # segment de 1 Mo demandait 16 s, quand les autres avaient fini en 0,5 s.
        started = time.time()
        job = self.wait(self.add("/tortoise/mid.bin").id, {"completed", "failed"}, timeout=30)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertLess(time.time() - started, 8)

    def test_a_stalled_connection_is_reopened_without_waiting_for_the_timeout(self):
        started = time.time()
        job = self.wait(self.add("/stall/mid.bin").id, {"completed", "failed"}, timeout=60)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertLess(time.time() - started, 12, "sans attendre les 30 s du délai réseau")

    def test_pause_does_not_wait_for_a_stalled_connection(self):
        job = self.add("/stall/mid.bin")
        time.sleep(1.5)  # les autres connexions ont fini ; celle du début est bloquée
        started = time.time()
        self.engine.pause(job.id)
        self.wait(job.id, {"paused"})
        self.assertLess(time.time() - started, 2, "la pause n'attend pas le délai réseau")

    def test_a_connection_cut_on_purpose_never_reads_the_raw_tls_bytes(self):
        # SSLSocket.shutdown retirait son chiffrement avant de couper : la lecture suivante
        # rendait les octets chiffrés en attente dans la socket, écrits dans le fichier
        # (une fois sur dix environ, sur une connexion coupée en plein envoi).
        ours, theirs = socket.socketpair()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        tls = context.wrap_socket(ours, do_handshake_on_connect=False)
        self.addCleanup(tls.close)
        self.addCleanup(theirs.close)
        theirs.sendall(b"\x17\x03\x03 un enregistrement TLS")  # en attente de déchiffrement
        httpdl.hang_up(SimpleNamespace(fp=SimpleNamespace(raw=SimpleNamespace(_sock=tls)), close=lambda: None))
        try:
            data = tls.recv(1024)
        except (ssl.SSLError, OSError, ValueError):
            data = b""  # ce que _fetch attrape : connexion perdue, rien d'écrit
        self.assertEqual(data, b"")

    def test_file_changed_on_server_restarts(self):
        fx.make_file("changing.bin", 24 * 1024 * 1024, seed="v1")
        job = self.add("/range/changing.bin")
        time.sleep(0.4)
        self.engine.pause(job.id)
        self.assertEqual(self.wait(job.id, {"paused"}).status, "paused")
        new_hash = fx.make_file("changing.bin", 24 * 1024 * 1024, seed="v2")  # nouvelle ETag
        self.engine.resume(job.id)
        job = self.wait(job.id, {"completed"})
        self.assertEqual(sha(job.path), new_hash)

    def test_inconsistent_server_falls_back_to_one_connection(self):
        # Chaque requête reçoit une ETag différente : les requêtes partielles
        # semblent toujours porter sur un « autre » fichier.
        fx.LOG.clear()
        job = self.add("/unstable/mid.bin")
        job = self.wait(job.id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertFalse(job.resumable)
        last_probe = max(i for i, (p, r, _) in enumerate(fx.LOG) if p == "/unstable/mid.bin" and r == "bytes=0-")
        self.assertEqual([r for p, r, _ in fx.LOG[last_probe + 1:] if p == "/unstable/mid.bin"], [],
                         "une seule requête après le repli")

    # ─── Disque ────────────────────────────────────────────────────────────

    def test_a_slow_disk_write_does_not_block_the_other_connections(self):
        entered, release = threading.Event(), threading.Event()
        real = os.pwrite

        def stuck_once(fd, data, position):  # une écriture qui traîne (disque lent)
            if not entered.is_set():
                entered.set()
                release.wait(10)
            return real(fd, data, position)

        with unittest.mock.patch.object(os, "pwrite", stuck_once):
            job = self.add("/range/mid.bin")
            self.assertTrue(entered.wait(10))
            runner = self.engine.runners[job.id]
            started = time.monotonic()
            before = runner.progress()["downloaded"]
            time.sleep(0.5)
            after = runner.progress()["downloaded"]
            self.assertLess(time.monotonic() - started, 1, "la progression ne doit pas attendre le disque")
            release.set()
            job = self.wait(job.id, {"completed"})
        self.assertGreater(after, before, "les autres connexions avancent pendant ce temps")
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])

    def test_saved_progress_never_promises_more_than_the_disk_has(self):
        # Sans point de reprise (fdatasync) pendant le test, la sauvegarde ne doit
        # rien promettre, même si l'affichage avance : c'est encore dans le cache.
        with unittest.mock.patch.object(httpdl, "SYNC_EVERY", 60):
            job = self.add("/range/big.bin")
            time.sleep(0.6)
            self.engine.save()
            stored = {j["id"]: j for j in json.loads(paths.jobs_path().read_text())}[job.id]
            self.assertTrue(any(pos > start for start, _, pos in job.public()["segments"]), "l'affichage avance")
            self.assertTrue(stored["segments"])
            self.assertTrue(all(pos == start for start, _, pos in stored["segments"]), stored["segments"])
            # La pause, elle, fait un point de reprise : tout ce qui est écrit est promis.
            self.engine.pause(job.id)
            job = self.wait(job.id, {"paused"})
        self.assertEqual(job.segments, job.bar)
        self.assertEqual(sum(pos - start for start, _, pos in job.segments), job.downloaded)
        self.engine.resume(job.id)
        self.assertEqual(sha(self.wait(job.id, {"completed"}).path), self.hashes["big.bin"])

    def test_unconfirmed_data_is_never_finished(self):
        def refused(fd):
            raise OSError(5, "Input/output error")  # disque débranché pendant le téléchargement

        with unittest.mock.patch.object(os, "fdatasync", refused):
            job = self.wait(self.add("/range/small.zip").id, {"failed", "completed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("le disque n'a pas confirmé", job.error)
        self.assertTrue(Path(job.path + ".pdm").exists(), "le fichier n'est pas présenté comme fini")
        self.assertFalse(Path(job.path).exists())

    @unittest.skipIf(httpdl._fallocate is None, "pas de fallocate dans la libc")
    def test_space_is_reserved_before_downloading(self):
        job = self.add("/range/big.bin")
        time.sleep(0.3)
        self.engine.pause(job.id)
        job = self.wait(job.id, {"paused"})
        self.assertLess(job.downloaded, 24 * 1024 * 1024)
        # Toute la place est prise, pas seulement ce qui est reçu (fichier creux).
        self.assertGreaterEqual(os.stat(job.path + ".pdm").st_blocks * 512, 24 * 1024 * 1024)
        self.engine.resume(job.id)
        self.assertEqual(sha(self.wait(job.id, {"completed"}).path), self.hashes["big.bin"])

    def test_a_disk_that_cannot_reserve_gets_a_sparse_file(self):
        def unsupported(fd, size):
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        with unittest.mock.patch.object(httpdl, "_fallocate", unsupported):
            job = self.wait(self.add("/range/mid.bin").id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])

    def test_a_full_disk_fails_before_downloading(self):
        def full(fd, size):
            raise OSError(errno.ENOSPC, "No space left on device")

        fx.LOG.clear()
        with unittest.mock.patch.object(httpdl, "_fallocate", full):
            job = self.wait(self.add("/range/big.bin").id, {"completed", "failed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("espace disque insuffisant", job.error)
        self.assertEqual(len([p for p, r, _ in fx.LOG if p == "/range/big.bin"]), 1, "rien de plus que la sonde")

    def test_short_disk_writes_are_completed(self):
        real = os.pwrite
        # Le noyau peut écrire moins que demandé : le reste ne doit pas devenir un trou.
        with unittest.mock.patch.object(os, "pwrite", lambda fd, data, pos: real(fd, data[:7000], pos)):
            job = self.wait(self.add("/range/small.zip").id, {"completed"})
        self.assertEqual(sha(job.path), self.hashes["small.zip"])

    # ─── Erreurs et refus ──────────────────────────────────────────────────

    def test_downloads_follow_the_categories_of_the_settings(self):
        categories = self.config.snapshot()["categories"]
        for category in categories:
            if category["id"] == "archive":
                category["folder"] = "Compresses"
            if category["id"] == "other":
                category["folder"] = "Divers"
        self.config.update({"categories": categories})
        archive = self.wait(self.add("/range/small.zip").id, {"completed"})
        other = self.wait(self.add("/range/mid.bin").id, {"completed"})
        self.assertEqual((archive.category, Path(archive.path).parent), ("archive", self.downloads / "Compresses"))
        self.assertEqual((other.category, Path(other.path).parent), ("other", self.downloads / "Divers"))

    def test_vanished_download_dir_is_not_recreated(self):
        # Disque externe débranché : le dossier choisi a disparu. Le recréer le
        # mettrait sur le disque interne, à l'insu de l'utilisateur.
        chosen = self.root / "ssd" / "PDM"
        chosen.parent.mkdir()
        self.config.update({"downloadDir": str(chosen)})
        shutil.rmtree(chosen.parent)
        job = self.wait(self.add("/range/small.zip").id, {"failed", "completed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("introuvable", job.error)
        self.assertFalse(chosen.exists())

        # Le dossier par défaut (Téléchargements), lui, est créé s'il manque ; les catégories aussi.
        class DefaultDir:
            def __init__(self, base):
                self.base = base

            def download_dir(self):
                return self.base

            def __getitem__(self, key):
                return None  # downloadDir non choisi

        base = self.root / "Telechargements"
        self.assertEqual(httpdl.target_dir(DefaultDir(base), "Videos"), base / "Videos")
        self.assertTrue((base / "Videos").is_dir())

    # ─── En-têtes rejoués du navigateur ────────────────────────────────────

    BROWSER = [
        ["User-Agent", "Mozilla/5.0 (X11; Linux x86_64) Chrome/130.0"], ["Accept-Language", "fr-FR,fr;q=0.9"],
        ["Sec-Fetch-Mode", "navigate"], ["Cookie", "_abck=ok; session=1"], ["Authorization", "Bearer secret"],
        ["Accept-Encoding", "gzip, br"], ["Range", "bytes=5-"], ["If-None-Match", '"ancien"'],
    ]

    def test_browser_headers_get_past_a_strict_server(self):
        refused = self.wait(self.add("/strict/small.zip").id, {"failed", "completed"})
        self.assertEqual((refused.status, refused.error), ("failed", "accès refusé (403)"))
        job = self.wait(self.add("/strict/small.zip", headers=self.BROWSER).id, {"failed", "completed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["small.zip"])  # en plusieurs connexions, toutes rejouées
        self.assertNotIn("headers", job.public(), "jamais envoyés à l'interface (cookies)")

    def test_replayed_headers_stay_safe(self):
        # /headers renvoie ce qu'il a reçu : téléchargé comme un fichier, puis relu.
        def received(path):
            job = self.wait(self.add(path, headers=self.BROWSER, filename="recu.json").id, {"completed"})
            return {name.lower(): value for name, value in json.loads(Path(job.path).read_text()).items()}

        same = received("/headers")
        self.assertEqual(same["accept-language"], "fr-FR,fr;q=0.9")
        self.assertEqual(same["authorization"], "Bearer secret")  # même site : gardé
        self.assertEqual(same["accept-encoding"], "identity")  # sinon les plages d'octets portent sur du compressé
        self.assertEqual(same["range"], "bytes=0-")  # celle du moteur, pas « bytes=5- »
        self.assertNotIn("if-none-match", same)  # sinon « 304 Not Modified » au lieu du fichier
        # Redirection vers un autre site : la session ne suit pas, le reste si.
        other = received("/cross/headers")
        self.assertNotIn("cookie", other)
        self.assertNotIn("authorization", other)
        self.assertEqual(other["accept-language"], "fr-FR,fr;q=0.9")

    def test_trapped_headers_are_refused(self):
        for bad in ([["X-Test", "a\r\nInjected: 1"]], [["Mauvais nom", "x"]], [["X", "y"]] * 41, [["X"]]):
            with self.assertRaises(ValueError, msg=repr(bad)[:60]):
                self.engine.add({"url": self.base + "/range/small.zip", "headers": bad})
        self.assertEqual(self.engine.jobs, {})

    # ─── Intégrité ─────────────────────────────────────────────────────────

    def test_every_finished_file_gets_its_sha256(self):
        job = self.wait(self.add("/range/big.bin").id, {"completed"})  # 8 connexions, octets dans le désordre
        self.assertEqual(job.sha256, self.hashes["big.bin"])
        self.assertIsNone(job.verified, "rien à quoi le comparer")
        self.assertEqual(job.public()["sha256"], self.hashes["big.bin"])
        unknown = self.wait(self.add("/chunked/small.zip").id, {"completed"})  # une connexion, taille inconnue
        self.assertEqual(unknown.sha256, self.hashes["small.zip"])

    def test_a_resumed_download_counts_what_it_already_had(self):
        job = self.add("/range/big.bin")
        time.sleep(0.8)
        self.engine.pause(job.id)
        self.wait(job.id, {"paused"})
        self.engine.save()
        second = self._engine()  # comme après un redémarrage : rien de calculé en mémoire
        second.resume(job.id)
        job = self.wait(job.id, {"completed"}, engine=second)
        self.assertEqual(job.sha256, self.hashes["big.bin"])

    def test_a_checksum_announced_by_the_server_is_checked(self):
        md5 = hashlib.md5(fx.FILES["mid.bin"]).hexdigest()
        for kind, expected in (("repr", ("sha-256", self.hashes["mid.bin"])),
                               ("rfc3230", ("sha-256", self.hashes["mid.bin"])),  # la plus sûre des deux
                               ("goog", ("md5", md5))):
            with self.subTest(kind):
                job = self.wait(self.add(f"/digest/{kind}/mid.bin").id, {"completed", "failed"})
                self.assertEqual(job.status, "completed", job.error)
                self.assertEqual(job.checksums, [{"algo": expected[0], "hex": expected[1], "source": "server"}])
                self.assertTrue(job.verified)

    def test_a_mirror_server_announces_the_checksum_on_its_redirect(self):
        # MirrorBrain (LibreOffice…) : la somme est sur la redirection, pas chez le miroir.
        job = self.wait(self.add("/mirrorbrain/good/mid.bin").id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.checksums, [{"algo": "sha-256", "hex": self.hashes["mid.bin"], "source": "server"}])
        self.assertTrue(job.verified)
        # Une redirection qui n'annonce pas de miroirs ne parle que d'elle-même.
        job = self.wait(self.add("/mirrorbrain/bare/mid.bin").id, {"completed", "failed"})
        self.assertEqual((job.status, job.checksums, job.verified), ("completed", [], None))

    # ─── Miroirs ───────────────────────────────────────────────────────────

    def mirror_requests(self, kind, name):
        return [(host, cookie) for host, path, cookie in fx.HOSTS if path == f"/mirror/{kind}/{name}"]

    def test_a_file_comes_from_its_mirrors_at_the_same_time(self):
        # Le serveur d'origine n'accepte qu'une connexion : le miroir prend les autres.
        fx.HOSTS.clear()
        job = self.add("/mirrorbrain/good/big.bin?limited", cookies="session=secret")
        sources = 0
        while job.status in ("queued", "downloading"):
            sources = max(sources, job.sources)
            time.sleep(0.05)
        job = self.wait(job.id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        self.assertTrue(job.verified)
        self.assertEqual(job.mirrors, [self.other + "/mirror/good/big.bin"])
        self.assertEqual(sources, 2, "le serveur d'origine et son miroir en même temps")
        mirror = self.mirror_requests("good", "big.bin")
        self.assertGreaterEqual(len(mirror), 3, "le miroir a servi des morceaux")
        origin = [cookie for host, path, cookie in fx.HOSTS if path == "/limited/1/big.bin"]
        self.assertTrue(origin and all(cookie == "session=secret" for cookie in origin))
        self.assertEqual({cookie for _, cookie in mirror}, {None}, "la session du site ne va pas chez ses miroirs")

    def test_connections_leave_a_slow_server_for_a_faster_mirror(self):
        # Origine à 64 Ko/s par connexion : 24 Mo prendraient 47 s. Le miroir, 32 fois plus rapide, les attire.
        fx.HOSTS.clear()
        start = time.time()
        job = self.add("/mirrorbrain/good/big.bin?crawl")
        sources = 0
        while job.status in ("queued", "downloading") and time.time() - start < 40:
            sources = max(sources, job.sources)
            time.sleep(0.05)
        job = self.wait(job.id, {"completed", "failed"})
        elapsed = time.time() - start
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        self.assertEqual(sources, 2)
        self.assertGreaterEqual(len(self.mirror_requests("good", "big.bin")), 4, "plusieurs connexions ont migré")
        self.assertLess(elapsed, 12, f"{elapsed:.1f} s : les connexions sont restées sur le serveur lent")

    def test_a_fast_server_keeps_a_short_download_to_itself(self):
        # Un miroir inconnu coûterait plus qu'il ne rapporterait : le fichier est là dans la seconde.
        fx.HOSTS.clear()
        job = self.wait(self.add("/mirrorbrain/good/mid.bin").id, {"completed", "failed"})
        self.assertEqual((job.status, job.verified), ("completed", True))
        self.assertEqual(self.mirror_requests("good", "mid.bin"), [])

    def test_a_mirror_that_fails_is_left_out(self):
        for kind in ("stale", "down"):
            with self.subTest(kind):
                fx.HOSTS.clear()
                job = self.wait(self.add(f"/mirrorbrain/{kind}/mid.bin?limited").id, {"completed", "failed"})
                self.assertEqual(job.status, "completed", job.error)
                self.assertEqual(sha(job.path), self.hashes["mid.bin"])
                self.assertEqual(len(self.mirror_requests(kind, "mid.bin")), 1, "essayé une fois, puis écarté")

    def test_mirrors_are_only_used_with_a_checksum(self):
        fx.HOSTS.clear()
        job = self.wait(self.add("/mirrorbrain/nodigest/mid.bin?limited").id, {"completed", "failed"})
        self.assertEqual((job.status, job.checksums), ("completed", []))
        self.assertEqual(self.mirror_requests("good", "mid.bin"), [], "sans somme, un autre fichier passerait")

    def test_a_mirror_with_a_wrong_file_is_left_out_of_the_next_try(self):
        job = self.wait(self.add("/mirrorbrain/corrupt/mid.bin?limited").id, {"completed", "failed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("vérification échouée", job.error)
        self.assertIn("le prochain essai se passera des miroirs", job.error)
        self.assertIsNone(job.mirrors)
        fx.HOSTS.clear()
        self.engine.retry(job.id)
        job = self.wait(job.id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertEqual(self.mirror_requests("corrupt", "mid.bin"), [])

    def test_a_wrong_piece_is_downloaded_again_without_the_mirror_that_sent_it(self):
        # Le document Metalink donne la somme de chaque morceau : seuls les faux sont repris.
        job = self.wait(self.add("/mirrorbrain/corrupt/mid.bin?limited&meta4").id, {"completed", "failed"}, timeout=60)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertTrue(job.verified)
        self.assertIsNotNone(job.mirrors, "réparé : pas besoin de se passer des miroirs la prochaine fois")
        mirror = len(self.mirror_requests("corrupt", "mid.bin"))
        self.assertGreaterEqual(mirror, 2, "le miroir a envoyé des morceaux, tous faux")

    def test_the_metalink_document_alone_gives_the_checksum(self):
        job = self.wait(self.add("/mirrorbrain/nodigest/mid.bin?meta4").id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.checksums, [{"algo": "sha-256", "hex": self.hashes["mid.bin"], "source": "server"}])
        self.assertTrue(job.verified)

    def test_pieces_that_stay_wrong_fail_the_download(self):
        # Le document ment sur un morceau : réparé trois fois, toujours « faux », refusé.
        fx.LOG.clear()
        job = self.wait(self.add("/mirrorbrain/lying/mid.bin?meta4").id, {"completed", "failed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("vérification échouée : 1 morceau(x) faux, même après réparation", job.error)
        piece = f"bytes={3 * fx.PIECE}-{4 * fx.PIECE - 1}"
        self.assertEqual(sum(1 for _, r, _ in fx.LOG if r == piece), httpdl.MAX_REPAIRS)

    def test_a_download_taken_from_the_browser_still_hears_the_mirror_server(self):
        # Chrome a suivi la redirection : le moteur reçoit l'adresse du miroir, plus celle de départ.
        fx.HOSTS.clear()
        start = self.base + "/mirrorbrain/good/mid.bin?limited&meta4"
        job = self.add("/limited/1/mid.bin", startUrl=start, source="intercept")
        job = self.wait(job.id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.checksums, [{"algo": "sha-256", "hex": self.hashes["mid.bin"], "source": "server"}])
        self.assertTrue(job.verified)
        self.assertEqual(job.mirrors, [self.other + "/mirror/good/mid.bin"])
        self.assertTrue(job.metalink.endswith("/meta4/good/mid.bin"))
        self.assertTrue(self.mirror_requests("good", "mid.bin"), "le miroir annoncé a servi")
        self.assertNotIn("startUrl", job.public(), "rien de plus à envoyer à l'interface")

    def test_a_start_address_that_does_not_redirect_announces_nothing(self):
        fx.LOG.clear()
        job = self.wait(self.add("/range/mid.bin", startUrl=self.base + "/norange/mid.bin").id, {"completed", "failed"})
        self.assertEqual((job.status, job.checksums, job.mirrors), ("completed", [], []))
        self.assertIn(("/norange/mid.bin", "bytes=0-0"), [(p, r) for p, r, _ in fx.LOG], "un octet demandé, pas plus")
        for start in ("javascript:alert(1)", self.base + "/range/mid.bin", 42, "https://" + "x" * 9000):
            with self.subTest(start=str(start)[:30]):
                self.assertIsNone(self.add("/range/mid.bin", startUrl=start).startUrl)

    def test_a_mirror_never_gets_the_session_of_the_site(self):
        job = SimpleNamespace(headers=[["Cookie", "a=1"], ["Authorization", "Basic x"], ["Accept-Language", "fr"]],
                              userAgent=None, referer=None, cookies=None)
        request = httpdl.build_request(job, "https://miroir.example/f.iso", 0, None, foreign=True)
        self.assertEqual({k.lower() for k in request.headers}, {"accept-language", "accept-encoding", "range"})
        job = SimpleNamespace(headers=None, userAgent=None, referer="https://site.example/", cookies="a=1")
        request = httpdl.build_request(job, "https://miroir.example/f.iso", 0, None, foreign=True)
        self.assertNotIn("Cookie", request.headers)
        self.assertEqual(request.headers["Referer"], "https://site.example/")

    def test_a_file_that_does_not_match_is_never_delivered(self):
        fx.LOG.clear()
        job = self.wait(self.add("/digest/wrong/mid.bin").id, {"completed", "failed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("vérification échouée : SHA-256 différent de celui annoncé par le serveur", job.error)
        self.assertFalse(Path(job.path).exists(), "pas livré sous son nom")
        self.assertTrue(Path(job.path + ".pdm").exists())
        self.assertEqual((job.segments, job.downloaded, job.sha256), ([], 0, None))
        # On ne sait pas quels octets sont faux : « Réessayer » repart de zéro.
        fx.LOG.clear()
        self.engine.retry(job.id)
        job = self.wait(job.id, {"failed"})
        self.assertIn("bytes=0-", [r for p, r, _ in fx.LOG])
        self.assertIn("vérification échouée", job.error)

    def test_a_checksum_from_the_page_or_the_user_is_checked(self):
        md5 = hashlib.md5(fx.FILES["small.zip"]).hexdigest()
        page = [{"algo": "md5", "hex": md5.upper(), "source": "page"}]
        job = self.wait(self.add("/range/small.zip", checksums=page).id, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.checksums, [{"algo": "md5", "hex": md5, "source": "page"}])
        self.assertTrue(job.verified)
        wrong = [{"algo": "sha-256", "hex": "0" * 64, "source": "user"}]
        job = self.wait(self.add("/range/small.zip", checksums=wrong).id, {"completed", "failed"})
        self.assertEqual(job.status, "failed")
        self.assertIn("différent de celui donné (attendu 00000000…, obtenu", job.error)

    def test_checksums_sent_with_a_download_are_checked(self):
        url = self.base + "/range/small.zip"
        for bad in ([{"algo": "sha-256", "hex": "0" * 64, "source": "server"}],  # seul le moteur l'écrit
                    [{"algo": "crc32", "hex": "0" * 8, "source": "page"}],
                    [{"algo": "md5", "hex": "0" * 31, "source": "page"}],
                    [{"algo": "md5", "hex": "g" * 32, "source": "page"}],
                    "md5=00", [{"algo": "md5", "hex": "0" * 32, "source": "page"}] * 5):
            with self.assertRaises(ValueError, msg=repr(bad)[:60]):
                self.engine.add({"url": url, "checksums": bad})
        self.assertEqual(self.engine.jobs, {})

    def test_the_probe_asks_for_the_checksum_unless_it_replays_the_browser(self):
        def received(**extra):
            job = self.wait(self.add("/headers", filename="recu.json", **extra).id, {"completed"})
            return {name.lower() for name in json.loads(Path(job.path).read_text())}

        self.assertTrue({"want-repr-digest", "want-digest"} <= received())
        self.assertFalse({"want-repr-digest", "want-digest"} & received(headers=self.BROWSER))

    def test_a_finished_file_is_checked_as_it_is_on_the_disk(self):
        job = self.wait(self.add("/range/mid.bin").id, {"completed"})
        md5 = hashlib.md5(fx.FILES["mid.bin"]).hexdigest()
        self.assertTrue(self.engine.verify(job.id, f"MD5: {md5}"))
        self.assertEqual((job.verified, job.stage), (True, None))
        self.assertEqual(job.checksums, [{"algo": "md5", "hex": md5, "source": "user"}])
        stages = {e["job"]["stage"] for e in self.events if e["type"] == "job" and e["job"]["id"] == job.id}
        self.assertIn("Vérification… 0 %", stages)
        # Abîmé après coup : relu, pas jugé d'après la somme du téléchargement.
        with open(job.path, "r+b") as f:
            f.write(b"x")
        self.assertFalse(self.engine.verify(job.id, f"{self.hashes['mid.bin']}  mid.bin"))
        self.assertFalse(job.verified)
        self.assertEqual(len(job.checksums), 1, "la somme donnée remplace la précédente")
        self.assertNotEqual(job.sha256, self.hashes["mid.bin"], "le SHA-256 affiché est celui du fichier actuel")
        for text in ("", "pas une somme", "sha-256=abcd"):
            with self.assertRaises(ValueError):
                self.engine.verify(job.id, text)
        broken = OSError(errno.EIO, "Input/output error")
        with unittest.mock.patch.object(checksum.Digester, "feed", side_effect=broken), \
                self.assertRaisesRegex(ValueError, "lecture impossible : Input/output error"):
            self.engine.verify(job.id, md5)
        last = [e["job"] for e in self.events if e["type"] == "job" and e["job"]["id"] == job.id][-1]
        self.assertIsNone(last["stage"], "la ligne ne reste pas figée sur « Vérification… »")
        os.unlink(job.path)
        with self.assertRaisesRegex(ValueError, "introuvable"):
            self.engine.verify(job.id, md5)

    # ─── Serveurs qui limitent les connexions ──────────────────────────────

    def busy_server(self, path, connections):
        """Lance un téléchargement et attend qu'il occupe `connections` places chez /limited/."""
        job = self.add(path)
        deadline = time.time() + 10
        while fx.LIMITED["active"] < connections and time.time() < deadline:
            time.sleep(0.02)
        return job

    def test_a_server_limiting_connections_is_followed_instead_of_failing(self):
        fx.LIMITED.update(peak=0, refused=0)
        job = self.wait(self.add("/limited/3/big.bin").id, {"completed", "failed"}, timeout=60)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        self.assertEqual(self.engine.hosts.limit("127.0.0.1"), 3)
        self.assertEqual(self.engine.hosts.connected, {})
        # Apprise d'emblée : les 5 connexions de trop (8 - 3), puis quelques refus isolés en fin
        # de segment (le serveur compte encore la connexion fermée), qui ne la font pas baisser.
        self.assertLessEqual(fx.LIMITED["refused"], 20, fx.LIMITED)
        self.assertEqual(self.engine.hosts.open, {}, "toutes les places sont rendues")

    def test_a_download_waits_while_another_fills_a_limited_server(self):
        first = self.busy_server("/limited/2/big.bin", 2)
        second = self.add("/limited/2/small.zip")
        stages, deadline = set(), time.time() + 60
        while second.status not in ("completed", "failed") and time.time() < deadline:
            stages.add(second.stage)
            time.sleep(0.05)
        second = self.wait(second.id, {"completed", "failed"})
        # Avant : son premier essai recevait 503 et il échouait aussitôt.
        self.assertEqual(second.status, "completed", second.error)
        self.assertIn(httpdl.WAITING, stages)
        self.assertEqual(sha(second.path), self.hashes["small.zip"])
        self.assertEqual(sha(self.wait(first.id, {"completed"}).path), self.hashes["big.bin"])
        self.assertEqual(self.engine.hosts.open, {})

    def test_a_full_site_does_not_hold_up_the_others(self):
        first = self.busy_server("/limited/2/big.bin", 2)
        started = time.time()
        # Même serveur de test, autre nom : pour le moteur, un autre site.
        other = self.engine.add({"url": self.other + "/range/small.zip"})
        other = self.wait(other.id, {"completed", "failed"}, timeout=10)
        self.assertEqual(other.status, "completed", other.error)
        self.assertLess(time.time() - started, 3)
        self.assertEqual(self.engine.jobs[first.id].status, "downloading")
        self.engine.cancel(first.id)
        self.wait(first.id, {"canceled"})
        self.assertEqual(self.engine.hosts.open, {})

    # ─── Limite de vitesse et plage horaire ────────────────────────────────

    def test_speed_limit_holds_for_one_file_and_is_shared_by_two(self):
        mib = 1024 * 1024
        self.config.update({"speedLimit": 3 * mib})
        start = time.time()
        job = self.wait(self.add("/range/mid.bin").id, {"completed"})  # 6 Mo : ~0,4 s sans limite
        self.assertEqual(sha(job.path), self.hashes["mid.bin"])
        self.assertTrue(1.5 < time.time() - start < 4, f"6 Mo à 3 Mo/s : {time.time() - start:.1f} s")
        # Deux fichiers ensemble : la limite porte sur le total (6,9 Mo → ~2,3 s), pas sur chacun.
        start = time.time()
        jobs = [self.add("/range/mid.bin"), self.add("/range/small.zip")]
        for job in jobs:
            self.wait(job.id, {"completed"})
        self.assertGreater(time.time() - start, 1.9)

    def test_scheduled_download_waits_for_its_window_and_keeps_its_progress(self):
        clock = {"now": self.at(14, 0)}
        self.engine.now = lambda: clock["now"]
        self.config.update({"speedLimit": 2 * 1024 * 1024})  # 24 Mo → ~12 s : le temps de fermer la plage en route
        # 14 h, hors plage (23:00 → 06:00) : le programmé attend, un normal passe.
        later = self.add("/range/big.bin", scheduled=True)
        self.wait(self.add("/range/small.zip").id, {"completed"})
        time.sleep(0.6)
        self.assertEqual(self.engine.jobs[later.id].status, "queued")
        # 23:30 : la plage s'ouvre, le tic d'horloge le lance.
        clock["now"] = self.at(23, 30)
        deadline = time.time() + 10
        while self.engine.jobs[later.id].downloaded < 1024 * 1024 and time.time() < deadline:
            time.sleep(0.1)
        # 06:00 : elle se ferme ; il retourne en file en gardant ce qu'il a reçu.
        clock["now"] = self.at(6, 0)
        job = self.wait(later.id, {"queued"})
        self.assertGreater(job.downloaded, 1024 * 1024)
        self.assertTrue(job.segments)
        # Plage suivante : il reprend là où il s'était arrêté et finit.
        self.config.update({"speedLimit": 0})
        fx.LOG.clear()
        clock["now"] = self.at(23, 0)
        job = self.wait(later.id, {"completed"})
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        ranges = [r for p, r, _ in fx.LOG if p == "/range/big.bin"]
        self.assertNotIn("bytes=0-", ranges, "reprise, pas un nouveau départ")

    def test_plus_tard_and_maintenant(self):
        self.engine.now = lambda: self.at(14, 0)  # hors plage
        job = self.add("/range/mid.bin", scheduled=True)
        time.sleep(0.6)
        self.assertEqual(self.engine.jobs[job.id].status, "queued")
        self.engine.program(job.id, scheduled=False)  # « Maintenant »
        self.assertFalse(self.wait(job.id, {"completed"}).scheduled)

    @staticmethod
    def at(hour, minute):
        return time.struct_time((2026, 10, 26, hour, minute, 0, 0, 299, -1))

    def test_video_quality_defaults_to_the_setting(self):
        self.config.update({"videoQuality": "720"})
        url = "https://exemple.org/video"
        # Rien de précisé : la qualité des réglages, notée dans le téléchargement.
        self.assertEqual(self.engine.add({"url": url, "kind": "ytdlp"}).preset, "720")
        self.assertEqual(self.engine.add({"url": url, "kind": "ytdlp", "preset": "480"}).preset, "480")
        file = self.engine.add({"url": self.base + "/range/absent.bin"})  # échoue tout de suite (404)
        self.assertIsNone(file.preset)
        self.wait(file.id, {"failed"})
        with self.assertRaises(ValueError):
            self.engine.add({"url": url, "kind": "ytdlp", "preset": "4k"})

    def test_404_fails_with_clear_message(self):
        job = self.add("/range/nope.bin")
        job = self.wait(job.id, {"failed"})
        self.assertEqual(job.error, "fichier introuvable (404)")

    def test_intercepted_html_page_is_rejected(self):
        with self.assertRaises(httpdl.Rejected):
            self.add("/html", source="intercept", filename="rapport.pdf", probe=True)
        self.assertEqual(self.engine.jobs, {})

    def test_list_html_page_fails_instead_of_being_saved(self):
        # Un lien de page (vidéo YouTube…) importé en « Fichier » : échec clair, aucun fichier créé.
        job = self.add("/html", source="list")
        job = self.wait(job.id, {"failed"})
        self.assertIn("Vidéo ou audio de la page", job.error)
        self.assertIsNone(job.path)
        # Ajoutée à la main, la même page reste téléchargeable : c'est un choix explicite.
        manual = self.wait(self.add("/html", source="manual").id, {"completed"})
        self.assertTrue(Path(manual.path).is_file())

    def test_probe_accepts_and_reuses_connection(self):
        fx.LOG.clear()
        job = self.add("/range/small.zip", source="intercept", filename="x.zip", probe=True)
        job = self.wait(job.id, {"completed"})
        self.assertEqual(sha(job.path), self.hashes["small.zip"])
        requests = [r for p, r, _ in fx.LOG if p == "/range/small.zip"]
        self.assertEqual(requests, ["bytes=0-"], "la réponse de la sonde sert au téléchargement")

    def test_cancel_removes_partial_file(self):
        job = self.add("/range/big.bin")
        time.sleep(0.5)
        part = Path(job.path + ".pdm")
        self.assertTrue(part.exists())
        self.engine.cancel(job.id)
        job = self.wait(job.id, {"canceled"})
        self.assertFalse(part.exists())
        self.assertEqual(job.downloaded, 0)

    def test_cancel_before_probe_finishes(self):
        self.engine.cancel("abc123")  # l'extension a abandonné pendant la sonde
        with self.assertRaises(httpdl.DownloadError):
            self.add("/range/small.zip", id="abc123", probe=True)

    # ─── File d'attente, noms, sécurité ────────────────────────────────────

    def test_queue_respects_max_parallel(self):
        self.config.update({"maxParallel": 1})
        jobs = [self.add("/range/mid.bin") for _ in range(3)]
        peak = 0
        deadline = time.time() + 40
        while time.time() < deadline and not all(j.status == "completed" for j in jobs):
            peak = max(peak, sum(1 for j in jobs if j.status == "downloading"))
            time.sleep(0.05)
        self.assertEqual(peak, 1)
        names = sorted(Path(self.wait(j.id, {"completed"}).path).name for j in jobs)
        self.assertEqual(names, ["mid (1).bin", "mid (2).bin", "mid.bin"])

    def test_the_queue_can_be_reordered_and_keeps_its_order(self):
        self.config.update({"maxParallel": 1})
        slow = self.add("/crawl/mid.bin")  # la seule place : les suivants attendent
        a, b, c = (self.add("/range/small.zip", filename=f"{name}.zip") for name in "abc")
        paused = self.add("/range/small.zip", filename="p.zip", paused=True)
        names = lambda queue: [job.filename for job in queue]  # noqa: E731
        self.assertEqual(names(self.engine.queue()), ["a.zip", "b.zip", "c.zip", "p.zip"])
        self.assertEqual(self.engine.move(c.id, 0), 0)
        self.assertEqual(self.engine.move(paused.id, -1, "cur"), 2, "en pause, il garde une place")
        self.assertEqual(self.engine.move(a.id, 0, "end"), 3)
        self.assertEqual(self.engine.move(b.id, 99), 3, "au-delà de la file : à son bout")
        self.assertEqual(names(self.engine.queue()), ["c.zip", "p.zip", "a.zip", "b.zip"])
        self.add("/range/small.zip", filename="d.zip", position=1)
        self.add("/range/small.zip", filename="e.zip")
        self.assertEqual(names(self.engine.queue()), ["c.zip", "d.zip", "p.zip", "a.zip", "b.zip", "e.zip"])
        with self.assertRaises(ValueError):
            self.engine.move(slow.id, 0)  # en cours : plus dans la file
        published = {e["job"]["id"] for e in self.events if e["type"] == "job" and e["job"]["order"] is not None}
        self.assertIn(c.id, published, "l'interface apprend les nouveaux rangs")
        # Sauvegardé ; et un téléchargement interrompu par un arrêt repart avant ceux ajoutés après lui.
        self.engine.save()
        restarted = Engine(self.config, Tools(self.config), lambda event: None)
        self.assertEqual(restarted.queue()[0].id, slow.id)
        self.assertEqual(names(restarted.queue())[1:], names(self.engine.queue()))
        # La file part dans son ordre (celui en pause attend).
        self.events.clear()
        self.engine.cancel(slow.id)
        last = self.engine.queue()[-1]
        self.wait(last.id, {"completed"})
        started = []
        for event in self.events:  # la progression de celui annulé peut encore arriver : on l'écarte
            if event["type"] == "job" and event["job"]["status"] == "downloading" and event["job"]["id"] != slow.id:
                name = event["job"]["filename"]
                started += [] if name in started else [name]
        self.assertEqual(started, ["c.zip", "d.zip", "a.zip", "b.zip", "e.zip"])
        self.assertEqual(self.engine.jobs[paused.id].status, "paused")

    def until_connections(self, job, count, timeout=10):
        deadline = time.time() + timeout
        while job.connections != count and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(job.connections, count)

    def test_the_connections_of_one_download_change_while_it_runs(self):
        job = self.add("/crawl/big.bin", maxConnections=2)  # 64 Ko/s par connexion : il dure
        self.until_connections(job, 2)
        self.engine.set_options(job.id, {"maxConnections": 6})
        self.until_connections(job, 6)  # ouvertes en route
        self.engine.set_options(job.id, {"maxConnections": 1})
        self.until_connections(job, 1)  # celles en trop lâchent leur morceau, sans attendre sa fin
        self.config.update({"connections": 3})
        self.engine.set_options(job.id, {"maxConnections": None})
        self.until_connections(job, 3)  # rendu au réglage général
        self.engine.cancel(job.id)
        self.wait(job.id, {"canceled"})

    def test_a_download_can_have_its_own_speed_limit(self):
        job = self.add("/range/big.bin", speedLimit=1024 * 1024)  # 1 Mo/s, au lieu d'environ 16
        started = time.time()
        time.sleep(2)
        rate = job.downloaded / (time.time() - started)
        self.assertLess(rate, 1.4 * 1024 * 1024)
        self.assertGreater(rate, 0.5 * 1024 * 1024)
        published = [e["job"] for e in self.events if e["type"] == "job" and e["job"]["id"] == job.id]
        self.assertEqual(published[0]["speedLimit"], 1024 * 1024, "l'interface le voit")
        self.engine.set_options(job.id, {"speedLimit": None})  # levée en route
        job = self.wait(job.id, {"completed"}, timeout=15)
        self.assertEqual(sha(job.path), self.hashes["big.bin"])
        with self.assertRaises(ValueError):
            self.engine.set_options(job.id, {"speedLimit": 2 * 1024 * 1024})  # déjà terminé
        other = self.add("/range/small.zip", paused=True)
        for bad in ({"speedLimit": 10}, {"maxConnections": 99}, {"maxConnections": "4"}, {"filename": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.engine.set_options(other.id, bad)

    def test_an_archive_is_extracted_and_the_end_program_runs_like_with_aria2(self):
        fx.FILES["outils.zip"] = make_zip({"outils/lisez-moi.txt": b"bonjour",
                                           "outils/bin/lancer": (b"#!/bin/sh", 0o755)})
        fx.VERSION["outils.zip"] = 1
        program = self.root / "fin.sh"
        program.write_text('#!/bin/sh\nprintf "%s\\n" "$@" "$PDM_URL" > "$PDM_PATH.args"\n')
        program.chmod(0o755)
        self.config.update({"extract": True, "onComplete": str(program)})
        job = self.wait(self.add("/range/outils.zip").id, {"completed"})
        deadline = time.time() + 10
        while (job.extracted is None or job.id in self.engine.finishing) and time.time() < deadline:
            time.sleep(0.05)
        self.assertIsNone(job.afterError)
        folder = Path(job.extracted)
        self.assertEqual((folder.name, folder.parent), ("outils", Path(job.path).parent))
        self.assertEqual((folder / "outils/lisez-moi.txt").read_bytes(), b"bonjour")
        self.assertTrue(os.access(folder / "outils/bin/lancer", os.X_OK))
        args = Path(job.path + ".args")
        while not args.exists() and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.1)  # le temps qu'il finisse d'écrire
        self.assertEqual(args.read_text().split("\n")[:4], [rpc.gid(job.id), "1", job.path, job.url],
                         "GID, nombre de fichiers, chemin : comme --on-download-complete d'aria2")
        # Un programme disparu entre-temps : le téléchargement reste terminé, la raison est dite.
        program.unlink()
        job = self.wait(self.add("/range/small.zip").id, {"completed"})
        while job.afterError is None and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn("programme de fin impossible", job.afterError)
        self.assertEqual(job.status, "completed")

    def test_the_computer_sleeps_once_everything_is_done(self):
        calls, notes = [], []
        self.engine._desktop = lambda title, body: notes.append(body)
        with unittest.mock.patch.object(finish, "power", calls.append), \
                unittest.mock.patch.object(finish, "POWER_DELAY", 0.4):
            with self.assertRaises(ValueError):
                self.engine.when_done("suspend")  # rien à attendre
            self.engine.seeds["t"] = None  # un torrent fini qui partage : il ne retarde rien
            with self.assertRaises(ValueError):
                self.engine.when_done("suspend")
            del self.engine.seeds["t"]
            with self.assertRaises(ValueError):
                self.engine.when_done("reboot")
            job = self.add("/range/mid.bin")
            self.engine.when_done("suspend")
            self.assertEqual(self.engine.power_state(), {"action": "suspend", "at": None})
            self.wait(job.id, {"completed"})
            deadline = time.time() + 5
            while self.engine.power_at is None and time.time() < deadline:
                time.sleep(0.02)
            self.assertIsNotNone(self.engine.power_at, "compte à rebours, une fois tout fini")
            self.assertEqual(calls, [], "pas avant la fin du délai")
            other = self.add("/crawl/mid.bin")  # du travail revient : le compte à rebours s'arrête
            time.sleep(0.6)
            self.assertEqual((calls, self.engine.power_at), ([], None))
            self.engine.cancel(other.id)
            while not calls and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(calls, ["suspend"])
            self.assertEqual(self.engine.power_state(), {"action": None, "at": None}, "une seule fois")
            self.assertIn("Mise en veille dans", notes[0])
            # Annulé pendant le compte à rebours : rien.
            job = self.add("/range/small.zip")
            self.engine.when_done("poweroff")
            self.wait(job.id, {"completed"})
            while self.engine.power_at is None and time.time() < deadline + 5:
                time.sleep(0.02)
            self.engine.when_done(None)
            time.sleep(0.6)
            self.assertEqual(calls, ["suspend"])
        states = [e["power"] for e in self.events if e["type"] == "power"]
        self.assertIn({"action": "poweroff", "at": None}, states, "l'interface suit l'état")

    def test_the_list_goes_out_page_by_page_and_nothing_is_skipped(self):
        pad = "x" * 2000
        jobs = [self.add(f"/range/small.zip?n={n}&pad={pad}", paused=True) for n in range(600)]
        newest_first = [job.id for job in reversed(jobs)]
        size = lambda page: len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode())  # noqa: E731
        page, after = self.engine.job_page()
        seen = [data["id"] for data in page]
        self.assertLessEqual(size(page), engine_mod.PAGE_BYTES)  # compact, comme le démon l'envoie
        self.assertEqual(seen, newest_first[:len(seen)])
        # Entre deux pages, la liste change : un retiré, un repris, un déplacé, un nouveau.
        gone = jobs[10]
        self.engine.remove(gone.id)
        self.engine.resume(jobs[0].id)
        self.engine.move(jobs[1].id, 0)
        self.add("/range/small.zip?nouveau", paused=True)
        while after:
            page, after = self.engine.job_page(after)
            self.assertLessEqual(size(page), engine_mod.PAGE_BYTES)
            seen += [data["id"] for data in page]
        self.assertEqual(seen, [i for i in newest_first if i != gone.id], "rien de sauté, rien en double")
        for bad in ("12", [1.0], [1.0, 2], ["a", "b"], [True, "x"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.engine.job_page(bad)
        with self.assertRaises(ValueError):
            self.add("/range/small.zip?" + "x" * engine_mod.MAX_URL)  # jamais plus gros qu'un message

    def test_a_failed_save_does_not_stop_the_engine(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        with unittest.mock.patch.object(engine_mod, "write_json_atomic", side_effect=full) as write:
            self.add("/range/small.zip", paused=True)
            self.engine.save()  # sans lever
            deadline = time.time() + 10
            while write.call_count < 3 and time.time() < deadline:
                time.sleep(0.1)
            self.assertGreaterEqual(write.call_count, 3, "retentée au battement suivant")
            self.assertTrue(self.engine.ticker.is_alive(), "le battement continue")
            self.assertTrue(self.engine.dirty)
        self.engine.save()
        self.assertEqual((self.engine.dirty, self.engine.save_error), (False, None))

    def test_aria2_options_of_an_imported_list_mean_what_they_mean_for_the_api(self):
        job = self.add("/range/small.zip", paused=True, options={
            "out": "renomme.zip", "checksum": "sha-256=" + self.hashes["small.zip"], "header": ["X-Jeton: 1"],
            "referer": "https://exemple.org/", "split": "4", "max-download-limit": "512K", "pause": "true",
            "dir": "/srv/ailleurs", "inconnue": "1"})  # une liste écrite pour aria2 : dir et l'inconnue, ignorés
        self.assertEqual((job.filename, job.referer, job.maxConnections, job.speedLimit, job.status),
                         ("renomme.zip", "https://exemple.org/", 4, 512 * 1024, "paused"))
        self.assertEqual(job.checksums[0]["source"], "user")
        self.assertEqual(job.headers, [["X-Jeton", "1"]])
        for bad in ({"out": "../.bashrc"}, {"split": "beaucoup"}, {"checksum": "sha-256=zz"}, {"out": 42}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.add("/range/small.zip", options=bad)

    def test_cookies_follow_same_host_redirect_only(self):
        job = self.engine.add({"url": self.base + "/redirect/cookies", "cookies": "session=secret"})
        same = Path(self.wait(job.id, {"completed"}).path).read_text()
        self.assertIn("session=secret", same)
        job = self.engine.add({"url": self.base + "/cross/cookies", "cookies": "session=secret"})
        cross = Path(self.wait(job.id, {"completed"}).path).read_text()
        self.assertNotIn("secret", cross)

    def test_jobs_file_is_private(self):
        job = self.add("/range/small.zip", cookies="a=b")
        self.wait(job.id, {"completed"})
        self.engine.save()
        mode = os.stat(Path(os.environ["PDM_DATA_DIR"]) / "jobs.json").st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_events_are_emitted(self):
        job = self.add("/range/mid.bin")
        self.wait(job.id, {"completed"})
        statuses = [e["job"]["status"] for e in self.events if e["type"] == "job" and e["job"]["id"] == job.id]
        self.assertIn("downloading", statuses)
        self.assertEqual(statuses[-1], "completed")
        self.assertTrue(all("cookies" not in e["job"] for e in self.events if e["type"] == "job"))


# Les tests où le transport compte, rejoués en HTTPS : presque tous les vrais
# téléchargements le sont, et un bug propre à TLS passe sans bruit en HTTP (c979d9c :
# des octets chiffrés écrits dans le fichier, invisibles ici, fréquents chez Kiwix).
TLS_TESTS = {
    "test_multi_connection_is_faster_and_exact",
    "test_pause_then_resume",
    "test_resume_after_daemon_restart",
    "test_unknown_size",
    "test_connection_drops_are_retried",
    "test_a_lagging_connection_does_not_hold_up_the_end",
    "test_a_stalled_connection_is_reopened_without_waiting_for_the_timeout",
    "test_pause_does_not_wait_for_a_stalled_connection",
    "test_file_changed_on_server_restarts",
    "test_a_mirror_server_announces_the_checksum_on_its_redirect",
    "test_a_file_comes_from_its_mirrors_at_the_same_time",
    "test_connections_leave_a_slow_server_for_a_faster_mirror",
    "test_a_mirror_that_fails_is_left_out",
    "test_a_wrong_piece_is_downloaded_again_without_the_mirror_that_sent_it",
    "test_a_download_taken_from_the_browser_still_hears_the_mirror_server",
    "test_a_server_limiting_connections_is_followed_instead_of_failing",
    "test_probe_accepts_and_reuses_connection",
    "test_cancel_removes_partial_file",
    "test_cookies_follow_same_host_redirect_only",
}


@unittest.skipUnless(shutil.which("openssl"), "openssl absent : pas de certificat de test")
class EngineTlsTest(EngineTest):
    TLS = True

    def test_a_server_whose_certificate_is_not_trusted_is_refused(self):
        # Le même serveur, mais signé par une autorité que personne ne connaît.
        _, *tls = fx.tls_files(Path(tempfile.mkdtemp(dir=TMP)))
        server = fx.start(tls=tls)
        self.addCleanup(server.server_close)  # après shutdown : les nettoyages se font à rebours
        self.addCleanup(server.shutdown)
        job = self.engine.add({"url": f"https://127.0.0.1:{server.server_port}/range/small.zip"})
        job = self.wait(job.id, {"completed", "failed"})
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, "connexion impossible : certificat du serveur refusé "
                                    "(unable to get local issuer certificate)")
        self.assertEqual(list(self.downloads.rglob("small.zip*")), [], "rien d'écrit sans certificat vérifié")


for _name in dir(EngineTest):
    if _name.startswith("test_") and _name not in TLS_TESTS:
        setattr(EngineTlsTest, _name, None)  # unittest ne lance que ce qui s'appelle


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RpcTest(unittest.TestCase):
    """L'API JSON-RPC compatible aria2 (rpc.py), appelée comme le ferait AriaNg, contre un vrai moteur."""

    @classmethod
    def setUpClass(cls):
        cls.server = fx.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.hash = fx.make_file("rpc.bin", 2 * 1024 * 1024)
        cls.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # jamais par un proxy

    def setUp(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(root / "data")
        (root / "data").mkdir()
        self.downloads = root / "dl"
        self.config = Config(root / "data" / "config.json")
        self.config.update({"downloadDir": str(self.downloads), "notify": False, "rpc": True, "rpcPort": free_port()})
        tools = Tools(self.config)
        tools.ready.set()
        self.engine = Engine(self.config, tools, lambda event: self.rpc.observe(event))  # comme le démon
        self.rpc = rpc.RpcServer(self.engine, self.config)
        self.engine.start()
        self.rpc.apply()
        self.addCleanup(self.rpc.stop)
        self.token = "token:" + rpc.read_secret()

    def post(self, body, headers=None, path="/jsonrpc", method="POST"):
        """(code HTTP, réponse décodée ou None, en-têtes de la réponse)"""
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.rpc.url().replace("/jsonrpc", path), data=data, method=method,
                                         headers=headers or {})
        try:
            with self.http.open(request, timeout=10) as resp:
                raw, code, answer = resp.read(), resp.status, resp.headers
        except urllib.error.HTTPError as e:
            raw, code, answer = e.read(), e.code, e.headers
            e.close()
        return code, json.loads(raw) if raw else None, answer

    def call(self, method, *params, token=True):
        code, reply, _ = self.post({"jsonrpc": "2.0", "id": "t", "method": method,
                                    "params": ([self.token] if token else []) + list(params)})
        self.assertEqual(code, 200)
        if "error" in reply:
            raise rpc.RpcError(reply["error"]["message"], reply["error"]["code"])
        return reply["result"]

    def until(self, g, states, timeout=30):
        """Attend l'un de ces états ; un état final, avec le thread du téléchargement fini."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = self.call("aria2.tellStatus", g)
            running = any(rpc.gid(job_id) == g for job_id in list(self.engine.runners))
            if status["status"] in states and not (status["status"] in rpc.STOPPED and running):
                return status
            time.sleep(0.05)
        self.fail(f"{g} : toujours {self.call('aria2.tellStatus', g)['status']}")

    # ─── Activation et secret ──────────────────────────────────────────────

    def test_nothing_listens_until_asked_and_never_beyond_this_machine(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        self.assertFalse(config["rpc"])
        quiet = rpc.RpcServer(self.engine, config)
        quiet.apply()
        self.assertFalse(quiet.running)
        self.assertEqual(self.rpc.server.server_address[0], "127.0.0.1")
        # Port déjà pris (par aria2 ?) : dit pourquoi, sans faire tomber le moteur.
        taken = rpc.RpcServer(self.engine, self.config)
        taken.apply()
        self.assertFalse(taken.running)
        self.assertIn("déjà pris", taken.error)

    def test_every_call_needs_the_secret_which_stays_private(self):
        for token in (None, "token:" + "x" * 43, self.token[len("token:"):]):
            with self.subTest(token=token), self.assertRaises(rpc.RpcError) as caught:
                self.call("aria2.getVersion", *([token] if token else []), token=False)
            self.assertEqual((caught.exception.code, str(caught.exception)), (1, "Unauthorized"))
        self.assertEqual(self.call("aria2.getVersion")["version"], rpc.API_VERSION)
        self.assertIn("aria2.addUri", self.call("system.listMethods", token=False))  # sans secret, comme aria2
        secret = self.token[len("token:"):]
        self.assertEqual(len(secret), 43, "256 bits")
        self.assertEqual(os.stat(rpc.secret_path()).st_mode & 0o777, 0o600)
        self.assertNotIn(secret, self.config.path.read_text(), "config.json est lisible par tous")
        old = self.token
        self.rpc.renew()
        with self.assertRaises(rpc.RpcError):
            self.call("aria2.getVersion", old, token=False)  # l'ancien ne vaut plus rien, aussitôt
        self.token = "token:" + rpc.read_secret()
        self.assertEqual(self.call("aria2.getSessionInfo").keys(), {"sessionId"})

    # ─── Téléchargements ───────────────────────────────────────────────────

    def test_a_download_is_added_and_followed_like_with_aria2(self):
        g = self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {"out": "copie.bin", "split": "16"})
        self.assertRegex(g, r"^[0-9a-f]{16}$")
        status = self.until(g, ("complete", "error"))
        self.assertEqual(status["status"], "complete", status.get("errorMessage"))
        size = str(2 * 1024 * 1024)
        self.assertEqual((status["totalLength"], status["completedLength"]), (size, size))  # des chaînes, comme aria2
        path = Path(status["files"][0]["path"])
        self.assertEqual((path.name, status["dir"]), ("copie.bin", str(path.parent)))
        self.assertEqual(sha(path), self.hash)
        self.assertEqual(self.call("aria2.tellStopped", 0, 10, ["gid", "status"]), [{"gid": g, "status": "complete"}])
        self.assertEqual(self.call("aria2.getGlobalStat")["numStopped"], "1")
        self.assertEqual(self.call("aria2.getUris", g), [{"uri": self.base + "/range/rpc.bin", "status": "used"}])
        self.assertEqual(self.call("aria2.removeDownloadResult", g), "OK")
        self.assertEqual(self.call("aria2.tellStopped", 0, 10), [])
        self.assertTrue(path.exists(), "le résultat est oublié, pas le fichier")

    def test_pause_resume_and_remove(self):
        g = self.call("aria2.addUri", [self.base + "/crawl/rpc.bin"])  # 64 Ko/s par connexion : plusieurs secondes
        self.until(g, ("active",))
        self.assertEqual(self.call("aria2.tellActive", ["gid"]), [{"gid": g}])
        self.assertEqual(self.call("aria2.pause", g), g)
        self.until(g, ("paused",))
        self.assertEqual([s["gid"] for s in self.call("aria2.tellWaiting", 0, 10)], [g])  # en pause : « waiting »
        with self.assertRaises(rpc.RpcError):
            self.call("aria2.removeDownloadResult", g)  # pas fini : remove d'abord
        self.call("aria2.unpause", g)
        self.until(g, ("active",))
        self.call("aria2.remove", g)
        self.until(g, ("removed",))
        self.assertEqual(self.call("aria2.purgeDownloadResult"), "OK")
        with self.assertRaises(rpc.RpcError) as caught:
            self.call("aria2.tellStatus", g)
        self.assertIn("introuvable", str(caught.exception))

    def test_lists_are_paged_like_aria2(self):
        gids = [self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {"pause": "true", "out": f"{i}.bin"})
                for i in range(3)]
        self.assertEqual([self.call("aria2.tellStatus", g, ["status"]) for g in gids], [{"status": "paused"}] * 3)
        page = lambda offset, num: [s["gid"] for s in self.call("aria2.tellWaiting", offset, num, ["gid"])]  # noqa: E731
        self.assertEqual(page(0, 2), gids[:2])
        self.assertEqual(page(2, 5), gids[2:])
        self.assertEqual(page(-1, 2), [gids[2], gids[1]], "depuis la fin, à rebours")
        self.assertEqual(page(-4, 2), [])
        self.assertEqual(self.call("aria2.unpauseAll"), "OK")
        for g in gids:
            self.assertEqual(self.until(g, ("complete", "error"))["status"], "complete")

    def test_several_addresses_are_mirrors_and_a_wrong_checksum_is_an_error(self):
        uris = [self.base + "/range/rpc.bin", self.base.replace("127.0.0.1", "localhost") + "/mirror/good/rpc.bin"]
        g = self.call("aria2.addUri", uris, {"checksum": "sha-256=" + self.hash})
        status = self.until(g, ("complete", "error"))
        self.assertEqual(status["status"], "complete", status.get("errorMessage"))
        self.assertEqual([u["uri"] for u in status["files"][0]["uris"]], uris)
        g = self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {"checksum": "sha-256=" + "0" * 64})
        status = self.until(g, ("complete", "error"))
        self.assertEqual((status["status"], status["errorCode"]), ("error", "1"))
        self.assertIn("vérification", status["errorMessage"])
        with self.assertRaises(ValueError):
            _mirrors(["http://miroir.example/rpc.bin"], "https://example.org/rpc.bin")  # jamais en clair

    def test_what_a_caller_asks_is_checked_before_anything_starts(self):
        url = self.base + "/range/rpc.bin"
        for uris, options, message in (
            ([url], {"out": "../.bashrc"}, "un nom de fichier"),
            ([url], {"dir": "/tmp"}, "PDM range les fichiers"),
            ([url], {"header": "X-A: b\r\nX-Injecté: 1"}, "en-tête"),
            ([url], {"max-upload-limit": "1M"}, "option non prise en charge"),
            ([url], {"split": "99"}, "connexions"),
            ([url], {"checksum": "sha-256=zz"}, "illisible"),
            ([url], {"out": 42}, "options"),
            (["file:///etc/passwd"], {}, "http ou https"),
            (["ftp://example.org/a"], {}, "http ou https"),
            ([], {}, "uris"),
            ([url, "javascript:alert(1)"], {}, "miroir refusé"),
        ):
            with self.subTest(uris=uris, options=options), self.assertRaises(rpc.RpcError) as caught:
                self.call("aria2.addUri", uris, options)
            self.assertIn(message, str(caught.exception))
        self.assertEqual(self.engine.jobs, {}, "aucun appel refusé n'a laissé de téléchargement")
        g = self.call("aria2.addUri", [url], {"dir": str(self.downloads), "pause": "true"})  # le dossier de PDM : oui
        self.assertEqual(self.call("aria2.tellStatus", g, ["status"]), {"status": "paused"})

    def test_the_queue_order_is_aria2s(self):
        gids = [self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {"pause": "true", "out": f"{i}.bin"})
                for i in range(3)]
        first = self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {"pause": "true"}, 0)
        order = lambda: [s["gid"] for s in self.call("aria2.tellWaiting", 0, 10, ["gid"])]  # noqa: E731
        self.assertEqual(order(), [first, *gids], "addUri à la place 0 : en tête")
        self.assertEqual(self.call("aria2.changePosition", gids[2], 0, "POS_SET"), 0)  # un nombre, comme aria2
        self.assertEqual(self.call("aria2.changePosition", first, 1, "POS_CUR"), 2)
        self.assertEqual(self.call("aria2.changePosition", gids[0], 0, "POS_END"), 3)
        self.assertEqual(order(), [gids[2], first, gids[1], gids[0]])
        for params in ((gids[0], 0, "POS_X"), (gids[0], "1", "POS_SET")):
            with self.subTest(params=params), self.assertRaises(rpc.RpcError) as caught:
                self.call("aria2.changePosition", *params)
            self.assertEqual(caught.exception.code, -32602)
        with self.assertRaises(rpc.RpcError):
            self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {}, -1)

    def test_per_download_options_like_aria2(self):
        g = self.call("aria2.addUri", [self.base + "/range/rpc.bin"],
                      {"pause": "true", "split": "4", "max-connection-per-server": "2", "max-download-limit": "512K"})
        options = self.call("aria2.getOption", g)
        self.assertEqual((options["split"], options["max-download-limit"]), ("2", str(512 * 1024)),
                         "le plus petit des deux, comme aria2")
        self.assertEqual(self.call("aria2.changeOption", g, {"split": "6", "max-download-limit": "0"}), "OK")
        options = self.call("aria2.getOption", g)
        self.assertEqual((options["split"], options["max-download-limit"]), ("6", "0"))
        for bad, message in (({"out": "x.bin"}, "changeOption"), ({"split": "99"}, "connexions"),
                             ({"max-download-limit": "1K"}, "vitesse"), ({"split": "six"}, "entiers")):
            with self.subTest(bad=bad), self.assertRaises(rpc.RpcError) as caught:
                self.call("aria2.changeOption", g, bad)
            self.assertIn(message, str(caught.exception))

    def test_global_options_are_the_settings(self):
        self.assertEqual(self.call("aria2.changeGlobalOption", {"max-concurrent-downloads": "2", "split": "4",
                                                                 "max-overall-download-limit": "1M"}), "OK")
        self.assertEqual((self.config["maxParallel"], self.config["connections"], self.config["speedLimit"]),
                         (2, 4, 1024 ** 2))
        options = self.call("aria2.getGlobalOption")
        self.assertEqual((options["max-concurrent-downloads"], options["split"]), ("2", "4"))
        for bad in ({"split": "99"}, {"split": "beaucoup"}, {"rpc-secret": "x"}):
            with self.subTest(bad=bad), self.assertRaises(rpc.RpcError):
                self.call("aria2.changeGlobalOption", bad)

    # ─── Requêtes ──────────────────────────────────────────────────────────

    def test_multicall_and_batches(self):
        g = self.call("aria2.addUri", [self.base + "/range/rpc.bin"], {"pause": "true"})
        results = self.call("system.multicall", [
            {"methodName": "aria2.tellStatus", "params": [self.token, g, ["status"]]},
            {"methodName": "aria2.getVersion", "params": []},  # chaque appel porte son secret
            {"methodName": "aria2.inconnue", "params": [self.token]},
            {"methodName": "system.multicall", "params": [[]]},
        ], token=False)
        self.assertEqual(results[0], [{"status": "paused"}], "un résultat : dans une liste")
        self.assertEqual(results[1], {"code": 1, "message": "Unauthorized"}, "une erreur : telle quelle")
        self.assertEqual((results[2]["code"], results[3]["code"]), (-32601, -32600))
        call = {"jsonrpc": "2.0", "method": "aria2.getVersion", "params": [self.token]}
        code, replies, _ = self.post([dict(call, id=1), call, dict(call, id=3, params=[])])
        self.assertEqual([r["id"] for r in replies], [1, 3], "sans id : une notification, sans réponse")
        self.assertEqual((replies[0]["result"]["version"], replies[1]["error"]["message"]),
                         (rpc.API_VERSION, "Unauthorized"))
        self.assertEqual(self.post(b"{pas du json")[1]["error"]["code"], -32700)
        self.assertEqual(self.post([call] * (rpc.MAX_CALLS + 1))[1]["error"]["code"], -32600)
        with self.assertRaises(rpc.RpcError) as caught:
            self.call("aria2.tellStatus")
        self.assertEqual(caught.exception.code, -32602)

    def test_web_pages_and_dns_rebinding_are_refused(self):
        call = {"jsonrpc": "2.0", "id": 1, "method": "aria2.getVersion", "params": [self.token]}
        port = self.rpc.server.server_port
        code, _, _ = self.post(call, {"Host": f"pdm.attaquant.example:{port}"})  # son domaine pointé sur 127.0.0.1
        self.assertEqual(code, 403)
        code, _, headers = self.post(call, {"Origin": "https://attaquant.example"})
        self.assertEqual(code, 403)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        self.config.update({"rpcOrigins": ["https://AriaNg.example/"]})
        code, reply, headers = self.post(call, {"Origin": "https://ariang.example"})
        self.assertEqual((code, headers["Access-Control-Allow-Origin"]), (200, "https://ariang.example"))
        self.assertEqual(reply["result"]["version"], rpc.API_VERSION)
        code, _, headers = self.post(None, {"Origin": "https://ariang.example"}, method="OPTIONS")
        self.assertEqual((code, headers["Access-Control-Allow-Methods"]), (204, "POST"))
        self.assertEqual(self.post(None, {"Origin": "https://attaquant.example"}, method="OPTIONS")[0], 403)
        self.assertEqual(self.post(None, method="GET")[0], 405, "pas de GET : aria2 y fait du JSONP")
        self.assertEqual(self.post(call, path="/rpc")[0], 404)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.putrequest("POST", "/jsonrpc")
        connection.putheader("Content-Length", str(rpc.MAX_BODY + 1))
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 413, "refusée sans lire le corps")
        connection.close()

    def test_job_ids_become_gids(self):
        self.assertEqual(rpc.gid("2089b05ecca3"), "00002089b05ecca3")
        self.assertRegex(rpc.gid("pas-hexadécimal"), r"^[0-9a-f]{16}$")

    # ─── WebSocket ─────────────────────────────────────────────────────────

    def socket(self, **kwargs):
        client = fx.WsClient(self.rpc.server.server_port, **kwargs)
        self.addCleanup(client.close)
        return client

    def no_socket_left(self):
        """Attend que le serveur ait fini avec les connexions fermées (leur thread se termine juste après)."""
        deadline = time.time() + 5
        while self.rpc.server.sockets and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.rpc.server.sockets, set())

    def test_websocket_answers_calls_and_announces_each_change(self):
        ws, listener = self.socket(), self.socket()  # l'un appelle, l'autre ne fait qu'écouter (aria2p…)
        self.assertEqual((ws.status, listener.status), (101, 101))
        self.assertEqual(ws.call("aria2.getVersion", self.token)["result"]["version"], rpc.API_VERSION)
        self.assertEqual(ws.call("aria2.getVersion", "token:faux")["error"]["message"], "Unauthorized")
        self.assertIn("aria2.onDownloadComplete", ws.call("system.listNotifications")["result"])
        g = ws.call("aria2.addUri", self.token, [self.base + "/range/rpc.bin"])["result"]
        for client in (ws, listener):
            self.assertEqual([client.notification() for _ in range(2)],
                             [("aria2.onDownloadStart", g), ("aria2.onDownloadComplete", g)])
        slow = ws.call("aria2.addUri", self.token, [self.base + "/crawl/rpc.bin"])["result"]
        self.assertEqual(ws.notification(), ("aria2.onDownloadStart", slow))
        ws.call("aria2.pause", self.token, slow)
        self.assertEqual(ws.notification(), ("aria2.onDownloadPause", slow))
        ws.call("aria2.unpause", self.token, slow)
        self.assertEqual(ws.notification(), ("aria2.onDownloadStart", slow))
        ws.call("aria2.remove", self.token, slow)
        self.assertEqual(ws.notification(), ("aria2.onDownloadStop", slow))
        bad = ws.call("aria2.addUri", self.token, [self.base + "/range/rpc.bin"],
                      {"checksum": "sha-256=" + "0" * 64})["result"]
        self.assertEqual([ws.notification() for _ in range(2)],
                         [("aria2.onDownloadStart", bad), ("aria2.onDownloadError", bad)])

    def test_notifications_follow_changes_of_state_not_progress(self):
        sent = []
        watcher = rpc.RpcServer(self.engine, self.config)
        watcher.server = SimpleNamespace(broadcast=lambda frame: sent.append(json.loads(frame[2:])))
        for job_id, status in (("a", "queued"), ("a", "downloading"), ("a", "downloading"),  # des progrès
                               ("a", "queued"), ("a", "downloading"),  # fin de la plage horaire, puis reprise
                               ("a", "completed"), ("b", "paused"), ("b", "queued"), ("b", "downloading"),
                               ("b", "paused"), ("c", "failed"), ("d", "queued")):
            watcher.observe({"type": "job", "job": {"id": job_id, "status": status}})
        for job_id in ("a", "b", "d"):
            watcher.observe({"type": "removed", "id": job_id})
        watcher.observe({"type": "config"})
        self.assertEqual([(m["method"].removeprefix("aria2.on"), m["params"][0]["gid"]) for m in sent], [
            ("DownloadStart", rpc.gid("a")), ("DownloadStart", rpc.gid("a")), ("DownloadComplete", rpc.gid("a")),
            ("DownloadStart", rpc.gid("b")), ("DownloadPause", rpc.gid("b")), ("DownloadError", rpc.gid("c")),
            ("DownloadStop", rpc.gid("b")), ("DownloadStop", rpc.gid("d")),  # retirés avant la fin : arrêtés
        ])

    def test_a_torrent_that_shares_is_still_active_like_with_aria2(self):
        sent = []
        watcher = rpc.RpcServer(self.engine, self.config)
        watcher.server = SimpleNamespace(broadcast=lambda frame: sent.append(json.loads(frame[2:])))
        for job in ({"status": "downloading"}, {"status": "completed", "seeding": True},
                    {"status": "completed", "seeding": True}, {"status": "completed", "seeding": False}):
            watcher.observe({"type": "job", "job": {"id": "t", **job}})
        self.assertEqual([m["method"] for m in sent], ["aria2.onDownloadStart", "aria2.onBtDownloadComplete",
                                                       "aria2.onDownloadComplete"], "les notifications d'aria2")
        job = engine_mod.Job(url="magnet:?xt=urn:btih:" + "ab" * 20, kind="torrent", status="completed",
                             size=1000, downloaded=1000, uploaded=420, seeding=True)
        with self.engine.lock:
            self.engine.jobs[job.id] = job
        g = rpc.gid(job.id)
        status = self.call("aria2.tellStatus", g, ["status", "seeder", "completedLength", "uploadLength"])
        self.assertEqual(status, {"status": "active", "seeder": "true", "completedLength": "1000",
                                  "uploadLength": "420"})
        self.assertIn(g, [s["gid"] for s in self.call("aria2.tellActive", ["gid"])])
        self.assertEqual(self.call("aria2.tellStopped", 0, 10, ["gid"]), [])
        with self.assertRaises(rpc.RpcError):  # pas fini pour aria2 : remove d'abord
            self.call("aria2.removeDownloadResult", g)
        self.assertEqual(self.call("aria2.changeGlobalOption", {"seed-ratio": "2.5", "seed-time": "90",
                                                                 "max-overall-upload-limit": "512K"}), "OK")
        self.assertEqual((self.config["seedRatio"], self.config["seedTime"], self.config["uploadLimit"]),
                         (2.5, 90, 512 * 1024))
        options = self.call("aria2.getGlobalOption")
        self.assertEqual((options["seed-ratio"], options["seed-time"], options["max-overall-upload-limit"]),
                         ("2.5", "90", "524288"))
        for bad in ({"seed-ratio": "beaucoup"}, {"seed-ratio": "-1"}, {"seed-time": "1e9"}):
            with self.subTest(bad=bad), self.assertRaises(rpc.RpcError):
                self.call("aria2.changeGlobalOption", bad)

    def test_websocket_refuses_web_pages_and_bad_handshakes(self):
        port = self.rpc.server.server_port
        for kwargs, code in (
            ({"origin": "https://attaquant.example"}, 403),  # pas de CORS pour un WebSocket : la seule barrière
            ({"host": f"pdm.attaquant.example:{port}"}, 403),
            ({"headers": {"Sec-WebSocket-Version": "8"}}, 400),
            ({"headers": {"Sec-WebSocket-Key": "Y291cnQ="}}, 400),
            ({"headers": {"Connection": "keep-alive"}}, 400),
        ):
            with self.subTest(**kwargs):
                self.assertEqual(self.socket(**kwargs).status, code)
        self.config.update({"rpcOrigins": ["https://ariang.example"]})
        page = self.socket(origin="https://AriaNg.example")
        self.assertEqual(page.status, 101)
        self.assertEqual(page.call("aria2.getVersion", self.token)["result"]["version"], rpc.API_VERSION)
        script = self.socket()
        self.config.update({"rpcOrigins": []})
        self.rpc.apply()  # ce que fait le démon quand ces réglages changent
        self.assertEqual(page.closed_with(), 1008, "une page retirée des réglages perd sa connexion")
        self.assertEqual(script.call("aria2.getVersion", self.token)["result"]["version"], rpc.API_VERSION)
        script.close()
        self.no_socket_left()
        with unittest.mock.patch.object(rpc, "MAX_SOCKETS", 2):
            self.assertEqual([self.socket().status for _ in range(3)], [101, 101, 503])

    def test_websocket_frames_are_checked(self):
        ws = self.socket()
        # Un message en deux morceaux, un ping au milieu : réassemblé, et le ping a sa réponse.
        call = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "aria2.getVersion", "params": [self.token]})
        ws.send(call[:10], fin=False)
        ws.send(b"bonjour", opcode=0x9)
        self.assertEqual(ws.receive(pong=False), (0xA, b"bonjour"))
        ws.send(call[10:], opcode=0x0)
        self.assertEqual(ws.message()["result"]["version"], rpc.API_VERSION)
        ws.send("{pas du json")
        self.assertEqual(ws.message()["error"]["code"], -32700)
        ws.send(b"\x03\xe8", opcode=0x8)
        self.assertEqual(ws.closed_with(), 1000, "sa fermeture est renvoyée, puis la connexion coupée")
        for frame, code in (
            ({"payload": "{}", "mask": False}, 1002),  # un client masque toujours
            ({"payload": b"\x00", "opcode": 0x2}, 1003),
            ({"payload": b"\xff\xfe"}, 1007),
            ({"payload": b"", "length": rpc.MAX_BODY + 1}, 1009),  # refusé sur l'annonce, sans rien lire
            ({"payload": b"", "opcode": 0x0}, 1002),  # une suite sans début
            ({"payload": b"x", "opcode": 0x9, "fin": False}, 1002),  # contrôle en morceaux
            ({"payload": b"x", "opcode": 0x3}, 1002),
        ):
            with self.subTest(code=code, **{k: v for k, v in frame.items() if k != "payload"}):
                ws = self.socket()
                ws.send(**frame)
                self.assertEqual(ws.closed_with(), code)

    def test_a_silent_client_is_cut_and_stopping_closes_every_socket(self):
        with unittest.mock.patch.object(rpc, "PING", 0.2):
            silent, alive = self.socket(), self.socket()
            deadline = time.time() + 1.5  # plus de trois pings
            while time.time() < deadline:
                self.assertIn("result", alive.call("aria2.getVersion", self.token))  # lit, donc répond aux pings
                time.sleep(0.05)
            frames, deadline = [], time.time() + 5
            while time.time() < deadline and (frame := silent.receive(pong=False)) is not None:
                frames.append(frame[0])
            self.assertIsNone(frame, "toujours ouverte")
            self.assertEqual(set(frames), {0x9})  # des pings sans réponse, puis coupé
            self.assertIn("result", alive.call("aria2.getVersion", self.token))
        self.rpc.stop()
        self.assertEqual(alive.closed_with(), 1001)

    def test_a_client_that_stops_reading_is_cut_rather_than_waited_for(self):
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        with unittest.mock.patch.object(rpc, "OUTBOX", 2):
            ws = rpc._WebSocket(ours, None)  # thread d'écriture pas démarré : rien ne part
        started = time.monotonic()
        for _ in range(3):
            ws.push(b"notification")
        self.assertLess(time.monotonic() - started, 1, "le moteur n'attend jamais")
        theirs.settimeout(5)
        self.assertEqual(theirs.recv(10), b"", "la file a débordé : coupé")


def make_zip(entries):
    """Une archive .zip en mémoire : {nom: contenu, ou (contenu, mode)}."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            data, mode = data if isinstance(data, tuple) else (data, 0o644)
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(info, data)
    return buffer.getvalue()


class FinishTest(unittest.TestCase):
    """Ce qui suit un téléchargement (finish.py) : surtout, des archives venues d'internet."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP)) / "Archives"
        self.dir.mkdir()

    def archive(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return str(path)

    def tar(self, name, members):
        """{nom: contenu} ; (sorte tarfile, cible) pour un lien ou un fichier spécial."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for member, data in members.items():
                info = tarfile.TarInfo(member)
                if isinstance(data, tuple):
                    info.type, info.linkname = data
                    archive.addfile(info)
                else:
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        return self.archive(name, buffer.getvalue())

    def test_archive_kinds(self):
        for name, kind in (("a.zip", "zip"), ("A.TAR.GZ", "tar"), ("a.tgz", "tar"), ("a.tar.xz", "tar"),
                           ("a.gz", None), (".zip", None), ("a.zip.part", None), (None, None)):
            self.assertEqual(finish.archive_kind(name), kind, name)

    def test_zip_and_tar_are_extracted_next_to_the_archive(self):
        path = self.archive("projet.zip", make_zip({"projet/a.txt": b"A", "projet/sous/b.txt": b"B"}))
        folder, skipped = finish.extract(path)
        self.assertEqual((Path(folder), skipped), (self.dir / "projet", 0))
        self.assertEqual((Path(folder) / "projet/sous/b.txt").read_bytes(), b"B")
        again, _ = finish.extract(path)
        self.assertEqual(Path(again).name, "projet (1)", "jamais par-dessus une extraction précédente")
        path = self.tar("source.tar.gz", {"source/x.c": b"int main;", "source/lien": (tarfile.SYMTYPE, "/etc/passwd"),
                                          "source/dur": (tarfile.LNKTYPE, "source/x.c"),
                                          "source/fifo": (tarfile.FIFOTYPE, "")})
        folder, skipped = finish.extract(path)
        self.assertEqual(Path(folder).name, "source")
        self.assertEqual(skipped, 3, "liens et fichiers spéciaux ignorés")
        self.assertEqual(sorted(p.name for p in (Path(folder) / "source").iterdir()), ["x.c"])

    def test_a_hostile_archive_writes_nothing(self):
        outside = self.dir.parent / "evil.txt"
        for name, data in (
            ("glisse.zip", make_zip({"ok.txt": b"1", "../evil.txt": b"!"})),
            ("absolu.zip", make_zip({"/tmp/evil.txt": b"!"})),
            ("windows.zip", make_zip({"..\\evil.txt": b"!"})),
            ("lecteur.zip", make_zip({"C:/evil.txt": b"!"})),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError) as caught:
                finish.extract(self.archive(name, data))
            self.assertIn("archive refusée", str(caught.exception))
        with self.assertRaises(ValueError):
            finish.extract(self.tar("glisse.tar.gz", {"../evil.txt": b"!"}))
        self.assertFalse(outside.exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.is_dir()), [], "aucun dossier laissé")
        with self.assertRaises(ValueError) as caught:
            finish.extract(self.archive("abime.zip", b"PK\x03\x04 pas une archive"))
        self.assertIn("illisible", str(caught.exception))

    def test_an_archive_that_does_not_fit_is_not_extracted(self):
        path = self.archive("gros.zip", make_zip({"gros.bin": bytes(1 << 20)}))
        full = SimpleNamespace(free=finish.MARGIN + 1000)
        with unittest.mock.patch.object(finish.shutil, "disk_usage", return_value=full), \
                self.assertRaises(ValueError) as caught:
            finish.extract(path)
        self.assertIn("pas assez de place", str(caught.exception))
        self.assertEqual([p.name for p in self.dir.iterdir()], ["gros.zip"])


HERMETIC = ["--enable-dht=false", "--enable-dht6=false", "--bt-enable-lpd=false", "--enable-peer-exchange=false"]


@unittest.skipUnless(shutil.which("aria2c"), "aria2c absent : sudo apt install aria2")
class TorrentTest(unittest.TestCase):
    """Torrents et liens magnet (torrent.py), contre un vrai essaim local : un tracker, un aria2c qui partage."""

    @classmethod
    def setUpClass(cls):
        cls.server = fx.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.tracker = cls.base + "/announce"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(self.root / "data")
        (self.root / "data").mkdir()
        self.downloads = self.root / "dl"
        self.config = Config(self.root / "data" / "config.json")
        # Sans partage après la fin, sauf dans les tests du partage : les autres regardent le téléchargement.
        self.config.update({"downloadDir": str(self.downloads), "notify": False, "seedRatio": 0})
        quiet = unittest.mock.patch.object(torrent, "DISCOVERY", HERMETIC)  # personne d'autre que l'essaim local
        quiet.start()
        self.addCleanup(quiet.stop)
        self.events = []
        tools = Tools(self.config)
        tools.ready.set()
        self.engine = Engine(self.config, tools, self.events.append)
        self.engine.start()
        self.addCleanup(self.engine.aria2.stop)

    def seed(self, name, files, upload_limit=None):
        """Partage ce contenu (octets, ou {chemin : octets} pour un dossier) ; renvoie (.torrent, empreinte)."""
        directory = Path(tempfile.mkdtemp(dir=self.root))
        for path, content in ({name: files} if isinstance(files, bytes) else
                              {f"{name}/{path}": content for path, content in files.items()}).items():
            (directory / path).parent.mkdir(parents=True, exist_ok=True)
            (directory / path).write_bytes(content)
        data, infohash = fx.make_torrent(self.tracker, name, files)
        seeder = fx.Seeder(directory, data, upload_limit)
        self.addCleanup(seeder.stop)
        self.seeder = seeder  # le dernier : un test l'arrête, pour que le moteur reste seul à avoir le contenu
        return data, infohash

    def wait(self, job, states, timeout=40):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if job.status in states and job.id not in self.engine.runners:
                return job
            time.sleep(0.05)
        self.fail(f"toujours {job.status} ({job.error})")

    def until(self, condition, timeout=20):
        deadline = time.time() + timeout
        while not condition() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(condition())

    def test_a_torrent_link_is_downloaded_from_its_peers(self):
        data = os.urandom(3 * 1024 * 1024 + 4321)
        fx.FILES["film.torrent"], infohash = self.seed("film.bin", data, upload_limit="1M")  # le temps de le voir
        fx.VERSION["film.torrent"] = 1
        job = self.wait(self.engine.add({"url": self.base + "/range/film.torrent", "kind": "torrent"}),
                        {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(Path(job.path), self.downloads / "Torrents" / "film.bin")
        self.assertEqual(Path(job.path).read_bytes(), data)
        self.assertEqual(job.infoHash, infohash)
        self.assertEqual([p.name for p in (self.downloads / "Torrents").iterdir()], ["film.bin"],
                         "son dossier caché est parti")
        self.assertEqual(os.stat(torrent.stored(job.id)).st_mode & 0o777, 0o600, "le .torrent, gardé pour reprendre")
        running = [e["job"] for e in self.events if e["type"] == "job" and e["job"]["status"] == "downloading"]
        self.assertTrue(any(j["sources"] for j in running), "ses pairs complets se voient")
        self.until(lambda: not self.engine.aria2.running)  # plus aucun torrent : aria2c s'arrête

    def test_a_magnet_link_brings_a_whole_folder(self):
        self.config.update({"torrentAsk": False})  # sans demander lesquels : tous ses fichiers
        files = {"lisez-moi.txt": b"bonjour\n", "images/a.bin": os.urandom(700_000),
                 "images/b.bin": os.urandom(900_000)}
        _, infohash = self.seed("collection", files)
        tracker = quote(self.tracker, safe="")
        job = self.engine.add({"url": f"magnet:?xt=urn:btih:{infohash}&dn=collection&tr={tracker}"})
        self.assertEqual((job.kind, job.filename, job.infoHash), ("torrent", "collection", infohash))
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        folder = self.downloads / "Torrents" / "collection"
        self.assertEqual(Path(job.path), folder)
        for path, content in files.items():
            self.assertEqual((folder / path).read_bytes(), content, path)
        self.assertEqual(sorted(p.name for p in (self.downloads / "Torrents").iterdir()), ["collection"])
        kept = torrent.stored(job.id).read_bytes()  # sa description, reçue des pairs, gardée en .torrent
        self.assertEqual(torrent.parse_torrent(kept)["infohash"], infohash)

    def test_a_paused_torrent_resumes_from_what_it_received_and_a_canceled_one_leaves_nothing(self):
        data = os.urandom(4 * 1024 * 1024)
        metainfo, _ = self.seed("lent.bin", data, upload_limit="512K")
        job = self.engine.add({"torrent": base64.b64encode(metainfo).decode()})
        self.until(lambda: job.downloaded > 1536 * 1024)
        self.engine.pause(job.id)
        job = self.wait(job, {"paused"})
        partial = job.downloaded
        staging = self.downloads / "Torrents" / f"{torrent.STAGING}{job.id}"
        self.assertTrue((staging / "lent.bin.aria2").exists(), "ce qui est reçu est gardé, avec son contrôle")
        resumed = len(self.events)
        self.engine.resume(job.id)
        time.sleep(1.5)  # à 512 Ko/s, repartir de zéro ne dépasserait pas ~0,8 Mo
        seen = [e["job"]["downloaded"] for e in self.events[resumed:]
                if e["type"] == "job" and e["job"]["id"] == job.id]
        self.assertGreaterEqual(max(seen), partial, "reprise, pas recommencement")
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual(Path(job.path).read_bytes(), data)

        metainfo, _ = self.seed("abandon.bin", os.urandom(4 * 1024 * 1024), upload_limit="256K")
        other = self.engine.add({"torrent": base64.b64encode(metainfo).decode()})
        self.until(lambda: other.downloaded > 0)
        self.engine.cancel(other.id)
        self.wait(other, {"canceled"})
        self.assertEqual([p.name for p in (self.downloads / "Torrents").iterdir()], ["lent.bin"], "rien de laissé")

    def test_the_api_adds_torrents_like_aria2(self):
        metainfo, infohash = self.seed("api.bin", os.urandom(600_000))
        api = rpc.Api(self.engine, self.config)
        api.secret = "s"
        g = api.dispatch("aria2.addTorrent", ["token:s", base64.b64encode(metainfo).decode()])
        status = api.dispatch("aria2.tellStatus", ["token:s", g, ["bittorrent", "infoHash"]])
        self.assertEqual((status["bittorrent"]["info"]["name"], status["infoHash"]), ("api.bin", infohash))
        magnet = api.dispatch("aria2.addUri", ["token:s", [f"magnet:?xt=urn:btih:{'ab' * 20}"], {"pause": "true"}])
        self.assertEqual(api.dispatch("aria2.tellStatus", ["token:s", magnet, ["infoHash"]]), {"infoHash": "ab" * 20})
        with self.assertRaises(rpc.RpcError):
            api.dispatch("aria2.addTorrent", ["token:s", base64.b64encode(b"pas un torrent").decode()])

    def collection(self, upload_limit=None):
        """Un torrent de trois fichiers, partagé : (.torrent, empreinte, fichiers)."""
        files = {"a.bin": os.urandom(300_000), "sous/b.bin": os.urandom(500_000), "c.bin": os.urandom(400_000)}
        metainfo, infohash = self.seed("coll", files, upload_limit)
        return metainfo, infohash, files

    def test_a_magnet_waits_for_the_files_to_be_chosen(self):
        _, infohash, files = self.collection()
        job = self.engine.add({"url": f"magnet:?xt=urn:btih:{infohash}&tr={quote(self.tracker, safe='')}",
                               "source": "magnet"})
        job = self.wait(job, {"paused", "failed"})
        self.assertEqual((job.status, job.choosing, job.fileCount), ("paused", True, 3), job.error)
        self.until(lambda: not self.engine.aria2.running)  # en attente du choix : aria2c n'a rien à faire
        listed = self.engine.torrent_files(job.id)
        self.assertEqual([(f["index"], f["path"], f["length"], f["selected"]) for f in listed],
                         [(1, "coll/a.bin", 300_000, True), (2, "coll/sous/b.bin", 500_000, True),
                          (3, "coll/c.bin", 400_000, True)])
        self.engine.choose(job.id, [2])
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        folder = Path(job.path)
        self.assertEqual((folder / "sous/b.bin").read_bytes(), files["sous/b.bin"])
        self.assertEqual(sorted(str(p.relative_to(folder)) for p in folder.rglob("*")), ["sous", "sous/b.bin"],
                         "les morceaux à cheval des autres fichiers ne restent pas")
        self.assertEqual(self.engine.jobs[job.id].public()["chosenCount"], 1)

    def test_a_torrent_file_waits_without_starting_and_resume_takes_everything(self):
        metainfo, _, files = self.collection()
        job = self.engine.add({"torrent": base64.b64encode(metainfo).decode(), "source": "manual"})
        self.assertEqual((job.status, job.choosing, job.fileCount), ("paused", True, 3))
        self.assertFalse(self.engine.aria2.running, "rien de lancé avant le choix")
        self.engine.resume(job.id)  # repris sans choisir : tout
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        for path, content in files.items():
            self.assertEqual((Path(job.path) / path).read_bytes(), content)
        # Sans le réglage, ou depuis un script : rien n'attend.
        self.config.update({"torrentAsk": False})
        other = self.engine.add({"torrent": base64.b64encode(self.collection()[0]).decode(), "source": "manual"})
        self.assertEqual(other.choosing, None)
        self.assertNotEqual(other.status, "paused")

    def test_the_choice_can_change_while_it_downloads(self):
        metainfo, _, files = self.collection(upload_limit="256K")
        job = self.engine.add({"torrent": base64.b64encode(metainfo).decode(), "source": "rpc"})  # un script : tout
        self.until(lambda: job.downloaded > 0)
        self.engine.choose(job.id, [1])
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        folder = Path(job.path)
        self.assertEqual((folder / "a.bin").read_bytes(), files["a.bin"])
        self.assertEqual([p.name for p in folder.rglob("*")], ["a.bin"])
        for bad in ([], [0], [4], ["1"], None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.engine.choose(job.id, bad) if bad is not None else self.engine.choose(job.id, [1])  # terminé

    def test_the_api_chooses_files_like_aria2(self):
        metainfo, _, _ = self.collection()
        api = rpc.Api(self.engine, self.config)
        api.secret = "s"
        g = api.dispatch("aria2.addTorrent", ["token:s", base64.b64encode(metainfo).decode(), [],
                                              {"select-file": "1,3", "pause": "true"}])
        listed = api.dispatch("aria2.getFiles", ["token:s", g])
        self.assertEqual([(f["index"], f["selected"]) for f in listed], [("1", "true"), ("2", "false"), ("3", "true")])
        self.assertEqual(api.dispatch("aria2.changeOption", ["token:s", g, {"select-file": "2"}]), "OK")
        self.assertEqual([f["selected"] for f in api.dispatch("aria2.getFiles", ["token:s", g])],
                         ["false", "true", "false"])
        with self.assertRaises(rpc.RpcError):
            api.dispatch("aria2.changeOption", ["token:s", g, {"select-file": "9"}])

    # ─── Partage, une fois fini ────────────────────────────────────────────

    def test_a_finished_torrent_is_shared_until_it_gave_back_its_size(self):
        self.config.update({"seedRatio": 1.0, "seedTime": 0})
        data = os.urandom(2 * 1024 * 1024 + 4321)
        metainfo, _ = self.seed("partage.bin", data)
        job = self.wait(self.engine.add({"torrent": base64.b64encode(metainfo).decode()}), {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        self.assertTrue(job.seeding)
        torrents = self.downloads / "Torrents"
        staging = torrents / f"{torrent.STAGING}{job.id}"
        self.assertEqual(Path(job.path), torrents / "partage.bin")
        self.assertEqual(Path(job.path).read_bytes(), data, "le fichier est à l'utilisateur dès la fin")
        self.assertEqual(os.stat(job.path).st_nlink, 2, "les mêmes données que celles qu'aria2c lit, sans copie")
        self.assertTrue(self.engine.has_work(), "le démon reste, le temps du partage")
        self.assertFalse(self.engine.has_work(sharing=False), "« éteindre quand tout est fini » n'attend pas le partage")
        self.assertNotIn(job.id, self.engine.runners, "il ne prend plus de place dans la file")

        self.seeder.stop()  # la source d'origine s'en va : le moteur est seul à avoir le contenu
        directory = Path(tempfile.mkdtemp(dir=self.root))
        leecher = fx.Leecher(directory, metainfo)
        self.addCleanup(leecher.stop)
        self.assertEqual(leecher.proc.wait(timeout=40), 0)
        self.assertEqual((directory / "partage.bin").read_bytes(), data, "reçu du moteur")

        self.until(lambda: not job.seeding)  # rendu sa taille : ratio 1,0 atteint
        self.assertGreaterEqual(job.uploaded, len(data))
        self.assertFalse(staging.exists(), "le partage fini, son dossier caché part")
        self.assertEqual([p.name for p in torrents.iterdir()], ["partage.bin"])
        self.assertEqual(Path(job.path).read_bytes(), data)
        self.assertEqual(os.stat(job.path).st_nlink, 1)
        shared = [e["job"] for e in self.events if e["type"] == "job" and e["job"].get("seeding")]
        self.assertTrue(any(j["upload"] > 0 for j in shared), "ce qu'il envoie se voit")
        self.until(lambda: not self.engine.aria2.running)
        self.assertFalse(self.engine.has_work())

    def test_sharing_keeps_only_the_chosen_files_and_stops_on_demand(self):
        self.config.update({"seedRatio": 5.0, "seedTime": 0})
        metainfo, _, files = self.collection()
        job = self.engine.add({"torrent": base64.b64encode(metainfo).decode(), "source": "rpc", "selection": [2]})
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual((job.status, job.seeding), ("completed", True), job.error)
        folder = Path(job.path)
        self.assertEqual(sorted(str(p.relative_to(folder)) for p in folder.rglob("*")), ["sous", "sous/b.bin"],
                         "chez l'utilisateur, rien que le fichier choisi, même pendant le partage")
        staging = self.downloads / "Torrents" / f"{torrent.STAGING}{job.id}"
        self.assertTrue((staging / "coll" / "a.bin").exists(), "les morceaux à cheval restent cachés, pour partager")

        api = rpc.Api(self.engine, self.config)
        api.secret = "s"
        g = rpc.gid(job.id)
        status = api.dispatch("aria2.tellStatus", ["token:s", g, ["status", "seeder", "completedLength"]])
        self.assertEqual(status, {"status": "active", "seeder": "true", "completedLength": str(job.size)},
                         "comme chez aria2 : fini, mais encore actif")
        self.engine.clear_finished()
        self.assertIn(job.id, self.engine.jobs, "il travaille encore : il reste")
        self.config.update({"uploadLimit": 64 * 1024})  # vaut aussitôt, même en cours
        self.until(lambda: self.engine.aria2.call("aria2.getGlobalOption")["max-overall-upload-limit"] == "65536")

        self.assertEqual(api.dispatch("aria2.remove", ["token:s", g]), g)  # chez aria2 : fin du partage
        self.until(lambda: not job.seeding)
        self.assertEqual(api.dispatch("aria2.tellStatus", ["token:s", g, ["status"]]), {"status": "complete"})
        self.assertFalse(staging.exists())
        self.assertEqual((folder / "sous/b.bin").read_bytes(), files["sous/b.bin"], "ses fichiers restent")
        with self.assertRaises(ValueError):
            self.engine.stop_sharing(job.id)  # déjà arrêté
        self.until(lambda: not self.engine.aria2.running)

    def restart(self):
        """Le démon s'arrête (les partages sont suspendus), puis repart : un nouveau moteur, la même liste."""
        self.engine.shutdown()
        self.events = []
        tools = Tools(self.config)
        tools.ready.set()
        self.engine = Engine(self.config, tools, self.events.append)
        self.engine.start()
        self.addCleanup(self.engine.aria2.stop)

    def test_sharing_cut_by_a_restart_resumes_after_checking_the_content(self):
        self.config.update({"seedRatio": 1.0, "seedTime": 0})
        data = os.urandom(3 * 1024 * 1024 + 77)
        metainfo, infohash = self.seed("repris.bin", data)
        job = self.wait(self.engine.add({"torrent": base64.b64encode(metainfo).decode()}), {"completed", "failed"})
        self.assertTrue(job.seeding, job.error)
        staging = self.downloads / "Torrents" / f"{torrent.STAGING}{job.id}"
        self.seeder.stop()  # le moteur reste seul à avoir le contenu
        time.sleep(1.2)  # qu'il compte un peu de partage
        announced = len(fx.ANNOUNCES)
        self.restart()
        self.assertTrue(staging.exists(), "suspendu : son dossier caché reste pour reprendre")
        job = self.engine.jobs[job.id]
        self.assertTrue(job.seeding)
        self.assertGreater(job.sharedFor, 0, "la limite de temps compte aussi d'avant l'arrêt")
        # Revérifié, il s'annonce de nouveau, complet : sans quoi le client suivant ne le trouverait pas.
        self.until(lambda: any(h == bytes.fromhex(infohash) and not left for h, _, left, _ in fx.ANNOUNCES[announced:]))

        directory = Path(tempfile.mkdtemp(dir=self.root))
        leecher = fx.Leecher(directory, metainfo)
        self.addCleanup(leecher.stop)
        self.assertEqual(leecher.proc.wait(timeout=40), 0)
        self.assertEqual((directory / "repris.bin").read_bytes(), data, "reçu du moteur, après son redémarrage")
        self.until(lambda: not job.seeding)
        self.assertGreaterEqual(job.uploaded, len(data))
        self.assertFalse(staging.exists())
        self.assertEqual(Path(job.path).read_bytes(), data)
        self.until(lambda: not self.engine.aria2.running)

    def test_a_file_changed_while_the_engine_was_stopped_is_not_shared_again(self):
        self.config.update({"seedRatio": 1.0, "seedTime": 0})
        metainfo, _ = self.seed("change.bin", os.urandom(1024 * 1024))
        job = self.wait(self.engine.add({"torrent": base64.b64encode(metainfo).decode()}), {"completed", "failed"})
        self.assertTrue(job.seeding, job.error)
        self.seeder.stop()
        self.engine.shutdown()
        with open(job.path, "r+b") as f:  # modifié sur place : les mêmes données que celles du dossier caché
            f.seek(500_000)
            f.write(b"modifie")
        self.restart()
        job = self.engine.jobs[job.id]
        self.until(lambda: not job.seeding)  # revérifié : une pièce n'est plus bonne
        self.assertFalse((self.downloads / "Torrents" / f"{torrent.STAGING}{job.id}").exists())
        with open(job.path, "rb") as f:
            f.seek(500_000)
            self.assertEqual(f.read(7), b"modifie", "son fichier est laissé tel qu'il l'a fait")
        self.until(lambda: not self.engine.aria2.running)

    def test_a_video_in_a_torrent_plays_while_the_rest_waits_its_turn(self):
        files = {"episode.mp4": os.urandom(6 * 1024 * 1024 + 123), "bonus.bin": os.urandom(2 * 1024 * 1024)}
        metainfo, _ = self.seed("saison", files, upload_limit="1M")  # ~8 s pour tout
        job = self.engine.add({"torrent": base64.b64encode(metainfo).decode(), "source": "rpc"})
        self.until(lambda: job.mediaFile is not None and job.status == "downloading" and job.path)
        self.assertTrue(job.public()["playable"])
        self.assertEqual(job.mediaFile[1:3], ("saison/episode.mp4", len(files["episode.mp4"])))
        with unittest.mock.patch.object(stream, "open_player", return_value=None):
            url = self.engine.play(job.id)["url"]
        self.addCleanup(self.engine.streams.stop)
        self.assertTrue(url.endswith("/episode.mp4"))
        runner = self.engine.runners[job.id]

        def steered():
            option = self.engine.aria2.call("aria2.getOption", runner.gid).get("bt-prioritize-piece", "")
            chosen = [f["selected"] for f in self.engine.aria2.call("aria2.getFiles", runner.gid)]
            return option.startswith("head=") and chosen == ["true", "false"]  # dans l'ordre du torrent
        self.until(steered)  # le début et la fin d'abord, et rien que lui, le temps qu'il finisse
        http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for wanted, expected in (("bytes=0-65535", files["episode.mp4"][:65536]),
                                 ("bytes=-100", files["episode.mp4"][-100:])):  # l'index d'un MP4 est souvent là
            with http.open(urllib.request.Request(url, headers={"Range": wanted}), timeout=40) as resp:
                self.assertEqual((resp.status, resp.read()), (206, expected), wanted)
        self.assertEqual(job.status, "downloading", "lu bien avant la fin")
        job = self.wait(job, {"completed", "failed"})
        self.assertEqual(job.status, "completed", job.error)
        for path, content in files.items():  # le reste a suivi : aria2c n'a pas cru le torrent fini
            self.assertEqual((Path(job.path) / path).read_bytes(), content, path)

    def test_removing_a_sharing_torrent_stops_it_and_keeps_its_file(self):
        self.config.update({"seedRatio": 1.0})
        data = os.urandom(600_000)
        metainfo, _ = self.seed("retire.bin", data)
        job = self.wait(self.engine.add({"torrent": base64.b64encode(metainfo).decode()}), {"completed", "failed"})
        self.assertTrue(job.seeding, job.error)
        path = Path(job.path)
        self.engine.remove(job.id)
        self.until(lambda: not self.engine.aria2.running)
        self.assertEqual([p.name for p in path.parent.iterdir()], ["retire.bin"])
        self.assertEqual(path.read_bytes(), data)

    def test_without_hard_links_a_torrent_is_put_away_without_sharing(self):
        self.config.update({"seedRatio": 1.0})
        data = os.urandom(600_000)
        metainfo, _ = self.seed("exfat.bin", data)
        refused = PermissionError(errno.EPERM, "Operation not permitted")  # ce que répond un disque FAT ou exFAT
        with unittest.mock.patch.object(torrent.os, "link", side_effect=refused):
            job = self.wait(self.engine.add({"torrent": base64.b64encode(metainfo).decode()}), {"completed", "failed"})
        self.assertEqual((job.status, job.seeding), ("completed", False), job.error)
        self.assertEqual(Path(job.path).read_bytes(), data)
        self.assertEqual([p.name for p in Path(job.path).parent.iterdir()], ["exfat.bin"])
        self.until(lambda: not self.engine.aria2.running)

    def test_aria2c_keeps_its_secret_out_of_sight(self):
        self.engine.aria2.acquire()
        try:
            aria2c = self.engine.aria2
            self.assertNotIn(aria2c.secret, Path(f"/proc/{aria2c.proc.pid}/cmdline").read_text(), "ps le montrerait")
            self.assertEqual(os.stat(paths.data_dir() / "aria2.conf").st_mode & 0o777, 0o600)
            # Les torrents qui partagent restent actifs dans aria2c : jamais un téléchargement n'y attend.
            self.assertEqual(aria2c.call("aria2.getGlobalOption")["max-concurrent-downloads"], "1000")
            with self.assertRaises(torrent.Aria2Error):
                aria2c.secret, real = "faux", aria2c.secret
                try:
                    aria2c.call("aria2.getVersion")
                finally:
                    aria2c.secret = real
            self.assertIn("version", aria2c.call("aria2.getVersion"))
        finally:
            self.engine.aria2.release()
        self.assertFalse(self.engine.aria2.running)


class StreamTest(unittest.TestCase):
    """Lire un fichier pendant qu'il se télécharge (stream.py) : ce qu'un lecteur demande, comme VLC le demande."""

    @classmethod
    def setUpClass(cls):
        cls.server = fx.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        fx.make_file("film.mp4", 24 * 1024 * 1024)
        fx.make_file("archive.bin", 1024 * 1024)
        cls.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # jamais par un proxy

    def setUp(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(root / "data")
        (root / "data").mkdir()
        self.config = Config(root / "data" / "config.json")
        self.config.update({"downloadDir": str(root / "dl"), "notify": False})
        tools = Tools(self.config)
        tools.ready.set()
        self.engine = Engine(self.config, tools, lambda event: None)
        self.engine.start()
        self.addCleanup(self.engine.streams.stop)
        self.data = fx.FILES["film.mp4"]

    def get(self, url, wanted=None, method="GET", host=None):
        """(code, en-têtes, octets) d'une requête au serveur de lecture."""
        headers = {"Range": wanted} if wanted else {}
        if host:
            headers["Host"] = host
        try:
            with self.http.open(urllib.request.Request(url, headers=headers, method=method), timeout=30) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()

    def play(self, path, until=lambda job: job.size and job.path):
        job = self.engine.add({"url": self.base + path})
        deadline = time.time() + 20
        while not until(job) and time.time() < deadline:
            time.sleep(0.02)
        with unittest.mock.patch.object(stream, "open_player", return_value=None) as opened:
            played = self.engine.play(job.id)
        opened.assert_called_once_with(played["url"], "video/mp4")
        self.assertIsNone(played["player"], "aucun lecteur : l'extension l'ouvrira dans un onglet")
        return job, played["url"]

    def test_a_video_plays_while_it_downloads_and_a_jump_is_fetched_first(self):
        self.config.update({"connections": 1})  # du début à la fin, à 2 Mo/s : la fin n'arriverait qu'après 11 s
        job, url = self.play("/range/film.mp4", until=lambda job: job.path and job.downloaded > 256 * 1024)
        self.assertTrue(url.endswith("/film.mp4"), "un nom que le lecteur reconnaît")
        code, headers, body = self.get(url, "bytes=0-65535")
        self.assertEqual((code, body), (206, self.data[:65536]))
        self.assertEqual(headers["Content-Range"], f"bytes 0-65535/{len(self.data)}")
        self.assertEqual((headers["Content-Type"], headers["Accept-Ranges"]), ("video/mp4", "bytes"))

        far = 22 * 1024 * 1024  # un saut vers la fin, où un MP4 range souvent son index
        started = time.time()
        code, _, body = self.get(url, f"bytes={far}-{far + 1024 * 1024 - 1}")
        self.assertEqual((code, body), (206, self.data[far:far + 1024 * 1024]))
        self.assertLess(time.time() - started, 5, "une connexion y est allée aussitôt")
        self.assertEqual(job.status, "downloading", "servi bien avant la fin du téléchargement")

        job = self.wait_done(job)
        self.assertEqual(sha(job.path), hashlib.sha256(self.data).hexdigest(), "le fichier reste exact")
        code, headers, body = self.get(url)  # fini : tout, d'un coup, sans Range
        self.assertEqual((code, headers["Content-Length"], body), (200, str(len(self.data)), self.data))

    def test_connections_take_turns_ahead_of_a_slow_playback(self):
        # Des connexions lentes (256 Ko/s chacune, 2 Mo/s à 8) : la tête seule ferait attendre la lecture.
        self.addCleanup(setattr, fx, "RATE", fx.RATE)
        fx.RATE = 256 * 1024
        job, url = self.play("/range/film.mp4")
        started = time.time()
        code, _, body = self.get(url, f"bytes=0-{6 * 1024 * 1024 - 1}")  # lu d'une traite, comme un lecteur
        elapsed = time.time() - started
        self.assertEqual((code, body), (206, self.data[:6 * 1024 * 1024]))
        # 6 Mo dans l'ordre : 12 s derrière la seule connexion de tête (3 Mo à 256 Ko/s, puis le segment suivant).
        self.assertLess(elapsed, 8, f"les connexions se relaient devant la lecture ({elapsed:.1f} s)")
        job = self.wait_done(job)
        self.assertEqual(sha(job.path), hashlib.sha256(self.data).hexdigest())

    def wait_done(self, job, timeout=40):
        deadline = time.time() + timeout
        while (job.status != "completed" or job.id in self.engine.runners) and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(job.status, "completed", job.error)
        return job

    def test_only_this_machine_with_the_token_is_served(self):
        job, url = self.play("/range/film.mp4")
        job = self.wait_done(job)
        size = len(self.data)
        token = url.split("/")[-2]
        self.assertEqual(self.get(url.replace(token, "x" * len(token)))[0], 404)
        self.assertEqual(self.get(url.split("/play/")[0] + "/")[0], 404)
        self.assertEqual(self.get(url, host="pdm.attaquant.example")[0], 403, "DNS rebinding")
        code, headers, _ = self.get(url, f"bytes={size}-")
        self.assertEqual((code, headers["Content-Range"]), (416, f"bytes */{size}"))
        code, _, body = self.get(url, "bytes=-100")  # les 100 derniers octets
        self.assertEqual((code, body), (206, self.data[-100:]))
        code, headers, body = self.get(url, method="HEAD")
        self.assertEqual((code, headers["Content-Length"], body), (200, str(size), b""))
        other = self.engine.add({"url": self.base + "/range/archive.bin"})
        with self.assertRaises(ValueError):  # ni vidéo ni musique
            self.engine.play(other.id)
        self.engine.remove(job.id)
        self.assertEqual(self.get(url)[0], 404, "retiré : plus rien")

    def test_the_system_player_opens_the_address(self):
        share = Path(tempfile.mkdtemp(dir=TMP))
        (share / "applications").mkdir()
        (share / "applications" / "vlc.desktop").write_text("[Desktop Entry]\nName=VLC media player\nExec=vlc %U\n")
        url = "http://127.0.0.1:1/play/t/film.mkv"
        found = {"gio": "/usr/bin/gio", "mpv": "/usr/bin/mpv"}
        with unittest.mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(share), "XDG_DATA_DIRS": ""}), \
                unittest.mock.patch.object(stream, "_detached") as launched, \
                unittest.mock.patch.object(stream.shutil, "which", side_effect=found.get):
            # Le désigné par le bureau, pour la variante x- du type (video/x-matroska) : lancé comme il le ferait.
            with unittest.mock.patch.object(stream, "_query_default",
                                            side_effect=lambda mime: "vlc.desktop" if mime == "video/x-matroska" else None):
                self.assertEqual(stream.open_player(url, "video/matroska"), "VLC media player")
            launched.assert_called_once_with(["gio", "launch", str(share / "applications" / "vlc.desktop"), url])
            launched.reset_mock()
            with unittest.mock.patch.object(stream, "_query_default", return_value=None) as asked:
                self.assertEqual(stream.open_player(url, "audio/flac"), "mpv")  # aucun désigné : un lecteur connu
                launched.assert_called_once_with(["/usr/bin/mpv", url])
                asked.reset_mock()
                self.assertEqual(stream.open_player(url, "application/zip"), "mpv")
                asked.assert_not_called()  # le programme par défaut d'un type quelconque n'est pas un lecteur
            found.pop("mpv")
            with unittest.mock.patch.object(stream, "_query_default", return_value=None):
                self.assertIsNone(stream.open_player(url, "video/mp4"))  # rien : le navigateur le lira
        # D'après son nom (/etc/mime.types) : l'un ou l'autre selon le système, open_player essaie les deux.
        self.assertIn(stream.mime_of("x.mkv", "application/octet-stream"), ("video/matroska", "video/x-matroska"))
        self.assertEqual(stream.mime_of("x.bin", "video/webm; codecs=vp9"), "video/webm")


class TorrentFileTest(unittest.TestCase):
    """Ce qui arrive d'internet avant aria2c : liens magnet et fichiers .torrent, lus avec méfiance."""

    def test_torrent_files_and_magnet_links_are_read(self):
        single, infohash = fx.make_torrent("http://t.example/announce", "f.bin", b"x" * 1000)
        self.assertEqual(torrent.parse_torrent(single), {"infohash": infohash, "name": "f.bin", "length": 1000,
                                                          "trackers": ["http://t.example/announce"],
                                                          "files": [["f.bin", 1000]]})
        folder, _ = fx.make_torrent("http://t.example/announce", "d", {"a": b"1" * 10, "b/c": b"2" * 5})
        self.assertEqual(torrent.parse_torrent(folder)["length"], 15)
        self.assertEqual(torrent.parse_torrent(folder)["files"], [["d/a", 10], ["d/b/c", 5]])  # l'ordre d'aria2
        self.assertEqual(torrent.magnet_hash(f"magnet:?xt=urn:btih:{infohash.upper()}&dn=f"), infohash)
        base32 = base64.b32encode(bytes.fromhex(infohash)).decode()
        self.assertEqual(torrent.magnet_hash(f"magnet:?dn=f&xt=urn:btih:{base32}"), infohash)

    def test_hostile_or_broken_input_is_refused(self):
        single, _ = fx.make_torrent("http://t.example/announce", "f.bin", b"x" * 1000)
        for data in (b"", b"pas un torrent", single[:-5], single + b"x", b"l" * 10000 + b"e" * 10000,
                     b"d4:infoi1ee", b"d4:info99999:xe", fx.bencode({"info": {"length": 1}})):
            with self.subTest(data=data[:20]), self.assertRaises(ValueError):
                torrent.parse_torrent(data)
        for url in ("magnet:?dn=sans-empreinte", "magnet:?xt=urn:btih:1234", "magnet:?xt=urn:sha1:" + "a" * 40):
            with self.subTest(url=url), self.assertRaises(ValueError):
                torrent.magnet_hash(url)
        for name in ("..", "a/b", "a\\b", "", "x\0"):
            self.assertFalse(torrent._safe(name), name)

    def test_a_torrent_file_on_the_disk_is_read_with_care(self):
        folder = Path(tempfile.mkdtemp(dir=TMP)) / "Téléchargements à moi"
        folder.mkdir()
        single, _ = fx.make_torrent("http://t.example/announce", "f.bin", b"x" * 1000)
        path = folder / "f.torrent"
        path.write_bytes(single)
        self.assertEqual(torrent.read_local(path), single)
        fifo = folder / "tube.torrent"
        os.mkfifo(fifo)  # sans personne pour y écrire : une lecture ordinaire attendrait pour toujours
        big = folder / "gros.torrent"
        with open(big, "wb") as f:
            f.truncate(torrent.MAX_TORRENT + 1)
        fake = folder / "faux.torrent"
        fake.write_text("pas un torrent")
        for bad, error in ((folder / "absent.torrent", "impossible de le lire"), (folder, "pas un fichier"),
                           (fifo, "pas un fichier"), (big, "plus de 10 Mo"), (fake, "illisible")):
            with self.subTest(bad=bad.name), self.assertRaises(ValueError) as caught:
                torrent.read_local(bad)
            self.assertIn(error, str(caught.exception))

        # Glissé dans un onglet, il arrive en file:// : le démon le lit, et le nom du .torrent ne compte plus.
        given = base64.b64encode(single).decode()
        spec = daemon._from_disk({"kind": "torrent", "url": path.as_uri(), "filename": "f.torrent", "source": "x"})
        self.assertEqual(spec, {"kind": "torrent", "url": None, "filename": None, "source": "x", "torrent": given})
        local = daemon._from_disk({"kind": "torrent", "url": "file://localhost" + quote(str(path))})
        self.assertEqual(local["torrent"], given)
        with self.assertRaises(ValueError):
            daemon._from_disk({"kind": "torrent", "url": "file://serveur/partage/f.torrent"})
        plain = {"kind": "http", "url": path.as_uri()}
        self.assertIs(daemon._from_disk(plain), plain, "un fichier ordinaire : refusé ensuite (http ou https)")

    def test_what_of_a_torrent_plays_while_it_downloads(self):
        pieces = (int("f0", 16), 8, 100)  # pièces de 100 octets : les 4 premières reçues
        self.assertEqual([torrent.covered(pieces, start, 800) for start in (0, 150, 399, 400, 750)],
                         [400, 250, 1, 0, 0])
        self.assertEqual(torrent.covered(pieces, 50, 300), 250, "jamais au-delà du fichier lu")
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        files = [["d/lisez-moi.txt", 10], ["d/film.mkv", 500], ["d/court.mp4", 300], ["d/.pad/0", 5]]
        self.assertEqual(torrent.media_file(files, None, config.category_for), (2, "d/film.mkv", 500, 10))
        self.assertEqual(torrent.media_file(files, [1, 3], config.category_for), (3, "d/court.mp4", 300, 510))
        self.assertIsNone(torrent.media_file(files, [1, 4], config.category_for))

    def test_sharing_ends_at_the_ratio_or_the_time_of_the_settings(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(root)
        config = Config(root / "config.json")
        engine = Engine(config, Tools(config), lambda event: None)
        job = engine_mod.Job(kind="torrent", size=1000)
        config.update({"seedRatio": 1.5, "seedTime": 0})
        self.assertFalse(engine._shared_enough(job, 1499, 10 ** 6), "sans limite de temps")
        self.assertTrue(engine._shared_enough(job, 1500, 0))
        config.update({"seedTime": 2})  # minutes
        self.assertFalse(engine._shared_enough(job, 0, 119))
        self.assertTrue(engine._shared_enough(job, 0, 120))
        config.update({"seedRatio": 0})  # plus de partage : ceux en cours s'arrêtent aussi
        self.assertTrue(engine._shared_enough(job, 0, 0))

    def test_a_share_that_will_not_resume_leaves_no_hidden_folder(self):
        def interrupted(case):
            """Un partage interrompu par l'arrêt du démon, comme il reste sur le disque → le moteur qui repart."""
            root = Path(tempfile.mkdtemp(dir=TMP))
            os.environ["PDM_DATA_DIR"] = str(root)
            folder = root / "dl" / "Torrents"
            hidden = folder / f"{torrent.STAGING}abc"
            hidden.mkdir(parents=True)
            (hidden / "f.bin").write_bytes(b"contenu")
            os.link(hidden / "f.bin", folder / "f.bin")
            torrent.keep("abc", fx.make_torrent("http://t.example/announce", "f.bin", b"contenu")[0])
            job = {"id": "abc", "url": "magnet:?xt=urn:btih:" + "ab" * 20, "kind": "torrent",
                   "status": "completed", "filename": "f.bin", "path": str(folder / "f.bin"), "size": 7,
                   "seeding": True, "uploaded": 5, "sharedFor": 60}
            config = Config(root / "config.json")
            if case == "fichier supprimé":
                os.unlink(folder / "f.bin")
            elif case == ".torrent perdu":
                torrent.forget("abc")
            elif case == "ratio atteint":
                job["uploaded"] = 7
            elif case == "temps écoulé":
                config.update({"seedTime": 1})
            elif case == "plus de partage":
                config.update({"seedRatio": 0})
            elif case == "sans reprise automatique":
                config.update({"autoResume": False})
            util.write_json_atomic(paths.jobs_path(), [job])
            return Engine(config, Tools(config), lambda event: None).jobs["abc"], hidden

        job, hidden = interrupted("rien")
        self.assertTrue(job.seeding and hidden.exists(), "tout est là : il reprendra (Engine.start)")
        for case in ("fichier supprimé", ".torrent perdu", "ratio atteint", "temps écoulé", "plus de partage",
                     "sans reprise automatique"):
            with self.subTest(case=case):
                job, hidden = interrupted(case)
                self.assertEqual((job.seeding, job.uploaded), (False, 5 if case != "ratio atteint" else 7))
                self.assertFalse(hidden.exists())
                if case != "fichier supprimé":
                    self.assertEqual(Path(job.path).read_bytes(), b"contenu", "le fichier, lui, reste")

    def test_a_torrent_opened_from_the_desktop_says_when_it_waits(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(root)
        config = Config(root / "config.json")
        config.update({"notify": False})  # les fins se taisent ; une question, elle, se pose
        engine = Engine(config, Tools(config), lambda event: None)
        notes = []
        engine._desktop = lambda title, body: notes.append((title, body))
        for source in ("desktop", "intercept", "cli"):
            engine._notify(engine_mod.Job(kind="torrent", url="magnet:?xt=urn:btih:" + "ab" * 20, filename="Saison 1",
                                          source=source, status="paused", choosing=True))
        self.assertEqual(notes, [("Torrent en attente", "Saison 1\nChoisis ses fichiers dans le gestionnaire PDM.")],
                         "depuis le navigateur, le gestionnaire s'ouvre ; un script ne choisit pas")

    def test_without_aria2c_a_torrent_is_refused_at_once(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["PDM_DATA_DIR"] = str(root)  # une liste vide, pas celle du test d'avant
        config = Config(root / "config.json")
        engine = Engine(config, Tools(config), lambda event: None)
        with unittest.mock.patch.object(torrent, "find", return_value=None), self.assertRaises(ValueError) as caught:
            engine.add({"url": "magnet:?xt=urn:btih:" + "ab" * 20})
        self.assertIn("aria2c absent", str(caught.exception))  # l'extension laisse alors faire le navigateur
        self.assertEqual(engine.jobs, {})


class ConfigTest(unittest.TestCase):
    def test_the_end_program_must_be_an_executable(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        config = Config(root / "config.json")
        self.assertEqual((config["extract"], config["onComplete"]), (False, None))
        script = root / "fin.sh"
        script.write_text("#!/bin/sh\n")
        for bad in ("fin.sh", str(root / "absent.sh"), str(script), str(root)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config.update({"onComplete": bad})
        script.chmod(0o755)
        self.assertEqual(config.update({"onComplete": str(script)})["onComplete"], str(script))
        self.assertIsNone(config.update({"onComplete": ""})["onComplete"])

    def test_rpc_settings_are_checked(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        self.assertEqual((config["rpc"], config["rpcPort"], config["rpcOrigins"]), (False, 6800, []))
        origins = [" https://AriaNg.example/ ", "chrome-extension://abcdefgh", "https://ariang.example"]
        self.assertEqual(config.update({"rpcOrigins": origins})["rpcOrigins"],
                         ["https://ariang.example", "chrome-extension://abcdefgh"])
        for bad in ("https://a.example", ["*"], ["null"], ["https://a.example/chemin"], ["file:///x"],
                    ["https://a.example"] * 11, [42]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update({"rpcOrigins": bad})
        for bad in (80, 70000, "6800"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update({"rpcPort": bad})

    def test_languages_are_normalized_and_checked(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        self.assertEqual((config["languages"], config["subtitles"], config["audioTracks"]), ("fr,es,en", True, True))
        self.assertEqual(config.update({"languages": " FR, es-419 ,fr,en "})["languages"], "fr,es-419,en")
        too_many = ",".join(a + b for a in "ab" for b in "abcdef")
        # Les codes deviennent des motifs pour yt-dlp : rien d'autre que des lettres, chiffres et tirets.
        for bad in ("", " , ", "fr;rm", "fr|.*", "français", too_many, 42):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update({"languages": bad})
        with self.assertRaises(ValueError):
            config.update({"subtitles": "oui"})

    def test_download_dir_is_checked_before_saving(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        config = Config(root / "config.json")
        good = root / "Documents"
        good.mkdir()
        # Dernier niveau créé ; « ~ » accepté.
        self.assertEqual(config.update({"downloadDir": str(good / "PDM")})["downloadDir"], str(good / "PDM"))
        self.assertTrue((good / "PDM").is_dir())
        self.assertIsInstance(config.snapshot()["effectiveDownloadDirFree"], int)
        self.assertEqual(Path(config.update({"downloadDir": "~"})["downloadDir"]), Path.home())
        config.update({"downloadDir": str(good)})
        file = root / "fichier.txt"
        file.write_text("x")
        cases = {
            "Documents/PDM": "chemin complet",
            str(root / "absent" / "PDM"): "n'existe pas (disque débranché",  # rien de fabriqué en chaîne
            str(file): "est un fichier",
        }
        if os.geteuid() != 0:  # root écrit partout
            locked = root / "lecture-seule"
            locked.mkdir(mode=0o555)
            cases[str(locked)] = "impossible d'écrire dans"
        for value, message in cases.items():
            with self.assertRaises(ValueError, msg=value) as caught:
                config.update({"downloadDir": value})
            self.assertIn(message, str(caught.exception))
        self.assertFalse((root / "absent").exists())
        self.assertEqual(config["downloadDir"], str(good), "un dossier refusé laisse l'ancien en place")
        self.assertEqual(list(good.glob(".pdm-essai-*")), [], "le fichier d'essai est effacé")
        self.assertIsNone(paths.free_space(root / "absent"))

    def test_categories_are_cleaned_and_checked(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        mine = {c["id"]: c for c in config.snapshot()["categories"]}
        self.assertEqual((mine["archive"]["folder"], mine["other"]["folder"]), ("Archives", "Generique"))
        self.assertIn("iso", mine["archive"]["exts"])
        self.assertTrue(config.snapshot()["categoriesDefault"])

        # Texte libre nettoyé : points, majuscules, doublons, espaces.
        mine["video"]["exts"] = " .MP4, mkv,mkv , webm "
        mine["archive"].update(folder="Compresses", exts=mine["archive"]["exts"] + ["dmg"])
        mine["program"]["exts"] = [e for e in mine["program"]["exts"] if e != "dmg"]
        mine["other"]["folder"] = "Divers"
        saved = {c["id"]: c for c in config.update({"categories": list(mine.values())})["categories"]}
        self.assertEqual(saved["video"]["exts"], ["mkv", "mp4", "webm"])
        self.assertEqual(config.category_for("film.MP4"), ("video", "Videos"))
        self.assertEqual(config.category_for("disque.dmg"), ("archive", "Compresses"))
        self.assertEqual(config.category_for("clip.avi", "video/x-msvideo"), ("video", "Videos"))  # le MIME rattrape
        self.assertEqual(config.category_for("data.bin"), ("other", "Divers"))
        self.assertEqual(config.folder_of("audio"), "Musique")

        def refused(change, message):
            broken = {cid: dict(c) for cid, c in saved.items()}
            change(broken)
            with self.assertRaises(ValueError) as caught:
                config.update({"categories": list(broken.values())})
            self.assertIn(message, str(caught.exception))

        refused(lambda c: c["image"].update(exts=["png", "mp4"]), "« mp4 » est à la fois dans Vidéos et dans Images")
        refused(lambda c: c["audio"].update(folder="videos"), "ont le même dossier")
        refused(lambda c: c["audio"].update(folder="Musique/Rock"), "nom de dossier « Musique/Rock » refusé")
        refused(lambda c: c["audio"].update(folder="Vidéos"), "refusé")  # accent : Chrome le refuserait
        refused(lambda c: c["audio"].update(folder=".cache"), "refusé")
        refused(lambda c: c["archive"].update(exts=["tar.gz"]), "gz plutôt que tar.gz")
        refused(lambda c: c.pop("image"), "les 7 catégories")
        self.assertEqual(config.category_for("disque.dmg"), ("archive", "Compresses"), "refus : rien n'a changé")

        # Retour aux catégories d'origine.
        self.assertTrue(config.update({"categories": None})["categoriesDefault"])
        self.assertEqual(config.category_for("disque.dmg"), ("program", "Programmes"))

    def test_speed_limit_and_window_are_checked(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        self.assertEqual((config["speedLimit"], config["windowStart"], config["windowEnd"]), (0, "23:00", "06:00"))
        self.assertEqual(config.update({"speedLimit": 2.5 * 1024 * 1024})["speedLimit"], 2621440)
        for bad in (1000, -1, "2M", True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update({"speedLimit": bad})
        for bad in ("24:00", "7:00", "midi", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update({"windowStart": bad})
        with self.assertRaises(ValueError) as caught:
            config.update({"windowStart": "06:00"})
        self.assertIn("début et fin sont identiques", str(caught.exception))

    def test_sharing_settings_are_checked(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        self.assertEqual((config["seedRatio"], config["seedTime"], config["uploadLimit"]), (1.0, 1440, 0))
        changed = config.update({"seedRatio": 2, "seedTime": 0, "uploadLimit": 100 * 1024})
        self.assertEqual((changed["seedRatio"], changed["seedTime"], changed["uploadLimit"]), (2.0, 0, 102400))
        for key, bad in (("seedRatio", -0.5), ("seedRatio", 101), ("seedRatio", True), ("seedRatio", "1"),
                         ("seedTime", -1), ("seedTime", 1.5), ("seedTime", 31 * 24 * 60),
                         ("uploadLimit", 512), ("uploadLimit", "1M"), ("uploadLimit", True)):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                config.update({key: bad})

    def test_video_quality_is_one_of_the_presets(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        self.assertEqual(config["videoQuality"], "best")
        self.assertEqual(config.update({"videoQuality": "480"})["videoQuality"], "480")
        for bad in ("4k", "", None, 720):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update({"videoQuality": bad})


class HostsTest(unittest.TestCase):
    def test_a_limit_is_what_the_server_proved_it_accepts(self):
        now = [0.0]
        hosts = Hosts(clock=lambda: now[0])
        self.assertTrue(all(hosts.take("site") for _ in range(5)), "rien d'appris : pas de limite")
        for _ in range(3):
            hosts.accepted("site")  # le serveur en accepte 3…
        self.assertTrue(hosts.refused("site"))  # … et refuse la 4e
        self.assertEqual(hosts.limit("site"), 3)
        self.assertTrue(hosts.refused("site"))  # la 5e aussi
        self.assertEqual(hosts.limit("site"), 3)
        self.assertFalse(hosts.take("site"), "plein : attendre")
        self.assertTrue(hosts.take("autre"), "chaque site a ses places")
        # On ferme une connexion, le serveur la compte encore un instant et refuse la suivante :
        # il en acceptait 3 à l'instant, la limite ne baisse pas.
        hosts.closed("site")
        hosts.give_back("site")
        self.assertTrue(hosts.take("site"))
        self.assertTrue(hosts.refused("site"))
        self.assertEqual(hosts.limit("site"), 3)
        # Passé PEAK_WINDOW, ces 3 ne prouvent plus rien : un refus avec 2 acceptées, c'est 2.
        now[0] += PEAK_WINDOW + 1
        self.assertTrue(hosts.take("site"))
        self.assertTrue(hosts.refused("site"))
        self.assertEqual(hosts.limit("site"), 2)
        # Une connexion acceptée au-delà de la limite la relève aussitôt.
        self.assertTrue(hosts.take("site", force=True))
        hosts.accepted("site")
        self.assertEqual(hosts.limit("site"), 3)
        # Sans refus, elle remonte d'une connexion à la fois, puis s'oublie.
        now[0] += RAISE_EVERY
        self.assertEqual(hosts.limit("site"), 4)
        now[0] += FORGET_AFTER
        self.assertIsNone(hosts.limit("site"), "un refus passager ne bride pas pour toujours")

    def test_a_lone_refusal_is_a_real_error(self):
        hosts = Hosts()
        hosts.take("site")
        self.assertFalse(hosts.refused("site"), "seule chez ce site : une vraie erreur")
        self.assertEqual(hosts.open, {"site": 1}, "elle garde sa place")
        self.assertIsNone(hosts.limit("site"))

    def test_what_counts_as_a_refusal(self):
        def status(code):
            return urllib.error.HTTPError("http://site/f", code, "", {}, None)

        self.assertTrue(httpdl.is_refusal(status(503)))
        self.assertTrue(httpdl.is_refusal(status(429)))
        self.assertFalse(httpdl.is_refusal(status(403)), "un lien neuf refusé : un vrai refus")
        self.assertTrue(httpdl.is_refusal(status(403), accepted=True), "un segment de plus : une limite")
        self.assertFalse(httpdl.is_refusal(status(404), accepted=True))
        self.assertTrue(httpdl.is_refusal(urllib.error.URLError(ConnectionRefusedError())))
        self.assertTrue(httpdl.is_refusal(http.client.RemoteDisconnected()))
        self.assertTrue(httpdl.is_refusal(TimeoutError()))
        self.assertFalse(httpdl.is_refusal(urllib.error.URLError(socket.gaierror())))


class LimiterTest(unittest.TestCase):
    def test_rate_is_respected_and_shared_between_readers(self):
        limiter = Limiter(lambda: 1_000_000)

        def read(total):
            for _ in range(total // 65536):
                time.sleep(limiter.take(65536))

        start = time.monotonic()
        readers = [threading.Thread(target=read, args=(1_000_000,)) for _ in range(3)]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join()
        elapsed = time.monotonic() - start
        self.assertTrue(2.4 < elapsed < 3.5, f"3 Mo à 1 Mo/s en tout : {elapsed:.2f} s")
        self.assertEqual(Limiter(lambda: 0).take(10 ** 9), 0.0)  # illimitée : jamais d'attente

    def test_http_rate_leaves_room_for_ytdlp_but_never_zero(self):
        config = Config(Path(tempfile.mkdtemp(dir=TMP)) / "config.json")
        config.update({"speedLimit": 4 * 1024 * 1024})
        engine = Engine.__new__(Engine)  # juste le calcul, sans démarrer de moteur
        engine.config, engine.ytdlp_reserved = config, 3 * 1024 * 1024
        self.assertEqual(engine._http_rate(), 1024 * 1024)
        engine.ytdlp_reserved = 4 * 1024 * 1024
        self.assertEqual(engine._http_rate(), 4 * 1024 * 1024 // 10)

    def test_window_may_cross_midnight(self):
        at = EngineTest.at
        self.assertTrue(in_window(at(23, 30), "23:00", "06:00"))
        self.assertTrue(in_window(at(3, 0), "23:00", "06:00"))
        self.assertFalse(in_window(at(6, 0), "23:00", "06:00"))
        self.assertFalse(in_window(at(14, 0), "23:00", "06:00"))
        self.assertTrue(in_window(at(13, 0), "12:00", "14:00"))


class DaemonIdleTest(unittest.TestCase):
    def test_idle_time_counts_from_when_it_is_seen_idle(self):
        # La course du CI : délai de 3 s, vérification toutes les 3 s, et un
        # téléchargement qui finit juste après une vérification.
        watcher = daemon.Daemon.__new__(daemon.Daemon)  # sans socket ni moteur réel
        watcher.clients, watcher.clients_lock = set(), threading.Lock()
        state = {"now": 0.0, "work": True}
        watcher.clock = lambda: state["now"]
        watcher.engine = SimpleNamespace(has_work=lambda: state["work"])
        watcher.rpc = SimpleNamespace(running=False)
        watcher.idle_since = None

        def check(at):
            state["now"] = at
            with unittest.mock.patch.object(daemon, "IDLE_EXIT", 3):
                return watcher._idle_too_long()

        # Deux vérifications sont séparées de 3 s plus un léger retard : c'est ce
        # retard qui faisait dépasser les « 3 s depuis la dernière fois occupé ».
        self.assertFalse(check(0.0))  # téléchargement en cours
        state["work"] = False  # fini à 0,1 s, juste après cette vérification
        self.assertFalse(check(3.01), "inactif depuis 2,9 s seulement : trop tôt pour s'arrêter")
        self.assertTrue(check(6.02))  # plus de 3 s depuis qu'on l'a vu inactif
        # Un client qui revient remet le compte à zéro.
        watcher.clients.add(object())
        self.assertFalse(check(9.03))
        watcher.clients.clear()
        self.assertFalse(check(12.04))
        self.assertTrue(check(15.05))
        # L'API JSON-RPC attend ses clients : le démon ne s'arrête pas sous elle.
        watcher.rpc.running = True
        self.assertFalse(check(30.0))
        self.assertFalse(check(60.0))

    def test_a_client_between_two_checks_delays_the_exit(self):
        # Le test du pont : Chrome arrive à 0,1 s, lance un téléchargement (fini à 2,9 s) et
        # part, le tout avant la première vérification, à 3,1 s. Aucune ne l'a vu : le démon
        # se croyait inactif depuis son démarrage, et s'arrêtait à cette vérification.
        state = {"now": 0.0}
        fakes = {name: unittest.mock.Mock() for name in ("Config", "Tools", "Engine", "RpcServer")}
        with unittest.mock.patch.multiple(daemon, time=SimpleNamespace(monotonic=lambda: state["now"]), **fakes):
            watcher = daemon.Daemon()  # démarré à 0 s
        watcher.engine = SimpleNamespace(has_work=lambda: False)
        watcher.rpc = SimpleNamespace(running=False)

        def check(at):
            state["now"] = at
            with unittest.mock.patch.object(daemon, "IDLE_EXIT", 3):
                return watcher._idle_too_long()

        def visit():  # un client qui se connecte puis part, servi par le vrai _serve
            ours, theirs = socket.socketpair()
            theirs.close()
            watcher._serve(ours)

        visit()
        self.assertFalse(check(3.1), "inactif depuis 0,2 s seulement : trop tôt pour s'arrêter")
        visit()  # un autre, à 5 s : l'attente repart après lui
        self.assertFalse(check(6.11))
        self.assertTrue(check(9.12))


class ChecksumTest(unittest.TestCase):
    DATA = b"PDM"
    SHA256 = hashlib.sha256(DATA).hexdigest()
    MD5 = hashlib.md5(DATA).hexdigest()

    def b64(self, algo):
        return base64.b64encode(hashlib.new(algo, self.DATA).digest()).decode()

    def headers(self, *pairs):
        message = http.client.HTTPMessage()
        for name, value in pairs:
            message[name] = value
        return message

    def found(self, *pairs, full=True, redirects=(), size=None):
        result = checksum.from_headers(self.headers(*pairs), full, redirects, size)
        return result and (result["algo"], result["hex"])

    def test_what_a_user_may_paste(self):
        for text, expected in (
            (f"sha-256={self.SHA256}", ("sha-256", self.SHA256)),  # --checksum d'aria2
            (f"SHA256: {self.SHA256.upper()}", ("sha-256", self.SHA256)),
            (f"  {self.SHA256}  pdm.tar.gz\n", ("sha-256", self.SHA256)),  # ligne de SHA256SUMS
            (f"md5 {self.MD5}", ("md5", self.MD5)),
            (self.MD5, ("md5", self.MD5)),  # reconnue à sa longueur
            (f"sha-256={self.b64('sha256')}", ("sha-256", self.SHA256)),  # base64, comme dans les en-têtes
            (f"sha1:{hashlib.sha1(self.DATA).hexdigest()}", ("sha-1", hashlib.sha1(self.DATA).hexdigest())),
        ):
            with self.subTest(text):
                self.assertEqual(tuple(checksum.parse(text).values()), expected)
        for text in ("", "   ", "abc", f"md5={self.SHA256}", f"crc32={self.MD5}", "z" * 64):
            with self.subTest(text), self.assertRaises(ValueError):
                checksum.parse(text)

    def test_what_a_server_may_announce(self):
        sha256, md5 = f"sha-256=:{self.b64('sha256')}:", self.b64("md5")
        self.assertEqual(self.found(("Repr-Digest", sha256)), ("sha-256", self.SHA256))
        self.assertEqual(self.found(("Repr-Digest", sha256), full=False), ("sha-256", self.SHA256))
        # Content-Digest porte sur le contenu de la réponse : un morceau, pour une plage.
        self.assertEqual(self.found(("Content-Digest", sha256)), ("sha-256", self.SHA256))
        self.assertIsNone(self.found(("Content-Digest", sha256), full=False))
        self.assertEqual(self.found(("Digest", f"MD5={md5},SHA-256={self.b64('sha256')}")), ("sha-256", self.SHA256))
        self.assertEqual(self.found(("Digest", f"md5={md5}")), ("md5", self.MD5))
        goog = (("x-goog-hash", "crc32c=AAAAAA=="), ("x-goog-hash", f"md5={md5}"))
        self.assertEqual(self.found(*goog, full=False), ("md5", self.MD5))
        self.assertIsNone(self.found(*goog, ("x-goog-stored-content-encoding", "gzip")))
        self.assertEqual(self.found(("Content-MD5", md5)), ("md5", self.MD5))
        self.assertIsNone(self.found(("Content-MD5", md5), full=False))
        self.assertIsNone(self.found(("Repr-Digest", sha256), ("Content-Encoding", "gzip")))
        self.assertIsNone(self.found(("Repr-Digest", "sha-256=:AAAA:"), ("Digest", "SHA-256=nope")))
        self.assertIsNone(self.found(("ETag", f'"{self.MD5}"')), "une ETag n'est pas une somme")
        # Un en-tête par somme, comme MirrorBrain : toutes comptent, pas seulement la première.
        self.assertEqual(self.found(("Digest", f"MD5={md5}"), ("Digest", f"SHA-256={self.b64('sha256')}")),
                         ("sha-256", self.SHA256))

    def test_a_mirror_server_announces_the_checksum_on_its_redirect(self):
        url = "https://download.example.org/office.tar.gz"
        digest = ("Digest", f"SHA-256={self.b64('sha256')}")
        mirror = ("Link", '<https://miroir.example.fr/office.tar.gz>; rel="duplicate"; pri=1; geo=fr')
        self.assertEqual(self.found(redirects=[(url, self.headers(mirror, digest))]), ("sha-256", self.SHA256))
        meta4 = ("Link", "<office.tar.gz.meta4>; rel=describedby; type=application/metalink4+xml")
        self.assertIsNone(self.found(redirects=[(url, self.headers(meta4, digest))]))
        self.assertIsNone(self.found(redirects=[(url, self.headers(digest))]))

    def test_hugging_face_announces_large_files_on_its_redirect(self):
        def redirect(url, etag, size="3"):
            return [(url, self.headers(("X-Linked-Etag", etag), ("X-Linked-Size", size)))]

        hub = "https://huggingface.co/org/model/resolve/main/model.safetensors"
        self.assertEqual(self.found(redirects=redirect(hub, f'"{self.SHA256}"'), size=3), ("sha-256", self.SHA256))
        sha1 = hashlib.sha1(self.DATA).hexdigest()  # petit fichier : la somme de git, pas celle du fichier
        self.assertIsNone(self.found(redirects=redirect(hub, f'"{sha1}"'), size=3))
        self.assertIsNone(self.found(redirects=redirect(hub, f'"{self.SHA256}"', size="4"), size=3))
        self.assertIsNone(self.found(redirects=redirect("https://example.org/x", f'"{self.SHA256}"'), size=3))

    def test_redirects_are_remembered_on_the_response(self):
        server = fx.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            fx.make_file("redirected.bin", 1000)
            with httpdl._opener.open(base + "/redirect/range/redirected.bin", timeout=5) as resp:
                self.assertEqual(resp.read(), fx.FILES["redirected.bin"])
                [(url, headers)] = resp.redirects
            self.assertEqual(url, base + "/redirect/range/redirected.bin")
            self.assertEqual(headers["Location"], base + "/range/redirected.bin")
        finally:
            server.shutdown()
            server.server_close()

    def test_the_digester_follows_the_file_in_order(self):
        fd, name = tempfile.mkstemp(dir=TMP)
        try:
            os.write(fd, self.DATA * 1000)
            digester = checksum.Digester(["sha-256", "md5"])
            self.assertFalse(digester.feed(fd, 3000, stop=lambda: True))
            self.assertTrue(digester.feed(fd, 1500))
            self.assertTrue(digester.feed(fd, 3000))
            self.assertEqual(digester.hexdigest("md5"), hashlib.md5(self.DATA * 1000).hexdigest())
            with self.assertRaises(OSError):
                digester.feed(fd, 3001)  # fichier plus court que prévu
        finally:
            os.close(fd)
            os.unlink(name)

    def test_the_digester_checks_each_piece_and_comes_back_to_the_first_wrong_one(self):
        data = bytes(range(256)) * 40  # 10 240 octets, 3 morceaux de 4 096 (le dernier plus court)
        pieces = {"length": 4096, "algo": "sha-1",
                  "hashes": [hashlib.sha1(data[i:i + 4096]).hexdigest() for i in range(0, len(data), 4096)]}
        fd, name = tempfile.mkstemp(dir=TMP)
        try:
            os.pwrite(fd, data[:5000] + b"!" + data[5001:], 0)  # le 2e morceau est faux
            digester = checksum.Digester(["sha-256"], pieces, len(data))
            self.assertTrue(digester.feed(fd, len(data)))
            self.assertEqual(digester.bad, [1])
            os.pwrite(fd, data[5000:5001], 5000)  # retéléchargé
            digester.rewind()
            self.assertEqual(digester.offset, 4096)
            self.assertTrue(digester.feed(fd, len(data)))
            self.assertEqual(digester.bad, [])
            self.assertEqual(digester.hexdigest("sha-256"), hashlib.sha256(data).hexdigest())
        finally:
            os.close(fd)
            os.unlink(name)

    def test_the_terminal_takes_a_checksum_for_one_file(self):
        from pdm_engine import cli

        url = "https://example.org/a.iso"
        *_, expected = cli._parse_add([url, "--checksum", f"sha-256={self.SHA256}"])
        self.assertEqual(expected, [{"algo": "sha-256", "hex": self.SHA256, "source": "user"}])
        for args in ([url, "--checksum", "abc"], ["--file", "x.txt", "--checksum", self.MD5],
                     [url, "--video", "--checksum", self.MD5]):
            with self.subTest(args), self.assertRaises(SystemExit):
                cli._parse_add(args)


class MetalinkTest(unittest.TestCase):
    def headers(self, *links):
        message = http.client.HTTPMessage()
        for link in links:
            message["Link"] = link
        return message

    def test_mirrors_come_in_the_server_order(self):
        origin = "https://download.example.org/office.tar.gz"
        redirect = self.headers(
            "<https://download.example.org/office.tar.gz.meta4>; rel=describedby; type=application/metalink4+xml",
            "<https://c.example/office.tar.gz>; rel=duplicate; pri=3",
            "<https://a.example/office.tar.gz>; rel=duplicate; pri=1; geo=fr",
            "<https://b.example/office.tar.gz>; rel=duplicate",
            "<https://p.example/office.tar.gz>; rel=duplicate; pri=9; pref",
            "<http://clair.example/office.tar.gz>; rel=duplicate; pri=1",  # en clair : refusé
            "<ftp://ftp.example/office.tar.gz>; rel=duplicate; pri=1",
            "<https://a.example/office.tar.gz>; rel=duplicate; pri=1",  # doublon
        )
        self.assertEqual(metalink.mirrors([(origin, redirect)]), [
            "https://p.example/office.tar.gz", "https://a.example/office.tar.gz",
            "https://c.example/office.tar.gz", "https://b.example/office.tar.gz",
        ])
        # Celui où la redirection mène déjà n'est pas un miroir de plus.
        self.assertNotIn("https://a.example/office.tar.gz",
                         metalink.mirrors([(origin, redirect)], exclude=["https://a.example/office.tar.gz"]))
        # Un site en http:// peut annoncer des miroirs en http://.
        plain = self.headers("<http://m.example/f.iso>; rel=duplicate")
        self.assertEqual(metalink.mirrors([("http://example.org/f.iso", plain)]), ["http://m.example/f.iso"])
        many = self.headers(*(f"<https://m{i}.example/f.iso>; rel=duplicate; pri={i}" for i in range(10)))
        self.assertEqual(len(metalink.mirrors([(origin, many)])), metalink.MAX_MIRRORS)

    def test_the_metalink_document_is_never_fetched_in_clear(self):
        meta4 = '<http://d.example/f.iso.meta4>; rel=describedby; type="application/metalink4+xml"'
        self.assertEqual(metalink.describedby([("https://d.example/f.iso", self.headers(meta4))]),
                         "https://d.example/f.iso.meta4")
        self.assertEqual(metalink.describedby([("http://d.example/f.iso", self.headers(meta4))]),
                         "http://d.example/f.iso.meta4")
        signature = '<f.iso.asc>; rel=describedby; type="application/pgp-signature"'
        self.assertIsNone(metalink.describedby([("https://d.example/f.iso", self.headers(signature))]))
        self.assertEqual(metalink.merge(["https://a.example/f"], ["http://b.example/f", "https://a.example/f",
                                                                  "https://c.example/f"], "https://d.example/f"),
                         ["https://a.example/f", "https://c.example/f"])

    def test_a_metalink_document_describes_its_file(self):
        data = b"PDM" * 1000
        document = fx._meta4("f.bin", data, "https://m.example/f.bin")
        described = metalink.parse(document, len(data))
        self.assertEqual(described["hashes"][0], {"algo": "sha-256", "hex": hashlib.sha256(data).hexdigest()})
        self.assertEqual(described["hashes"][1]["algo"], "md5")
        self.assertEqual(described["pieces"]["hashes"], [hashlib.sha1(data).hexdigest()])
        self.assertEqual(described["urls"], ["https://m.example/f.bin"])
        with self.assertRaisesRegex(ValueError, "absent"):
            metalink.parse(document, len(data) + 1)  # une autre version
        bomb = b'<?xml version="1.0"?><!DOCTYPE m [<!ENTITY a "aaaa">]><metalink>&a;</metalink>'
        with self.assertRaisesRegex(ValueError, "DOCTYPE"):
            metalink.parse(bomb, 3)
        with self.assertRaises(ValueError):
            metalink.parse(b"<html>pas ici</html>", 3)
        short = document.replace(f"<hash>{hashlib.sha1(data).hexdigest()}</hash>".encode(), b"")
        self.assertIsNone(metalink.parse(short, len(data))["pieces"], "des morceaux sans somme : pas de morceaux")


class UtilTest(unittest.TestCase):
    def test_a_message_too_big_for_chrome_never_cuts_the_channel(self):
        small = b'{"type":"job"}'
        self.assertIs(fit_for_chrome(small), small)
        big = json.dumps({"type": "reply", "reqId": 7, "ok": True, "jobs": ["x" * (1 << 20)]}).encode()
        error = json.loads(fit_for_chrome(big))
        self.assertEqual((error["reqId"], error["ok"]), (7, False), "la requête a sa réponse : une erreur")
        self.assertIn("trop grosse", error["error"])
        self.assertIsNone(fit_for_chrome(json.dumps({"type": "job", "job": "x" * (1 << 20)}).encode()))

    def test_sanitize_and_limits(self):
        self.assertEqual(util.sanitize_filename("a/b:c*?.mp4"), "a_b_c__.mp4")
        long = util.sanitize_filename("é" * 300 + ".mp4")
        self.assertLessEqual(len(long.encode()), util.MAX_NAME_BYTES)
        self.assertTrue(long.endswith(".mp4"))

    def test_content_disposition(self):
        self.assertEqual(util.filename_from_disposition("attachment; filename*=UTF-8''r%C3%A9union.pdf"), "réunion.pdf")
        self.assertEqual(util.filename_from_disposition('attachment; filename="a b.zip"'), "a b.zip")
        raw_utf8 = "attachment; filename=\"rÃ©sumÃ©.pdf\""  # UTF-8 lu en latin-1
        self.assertEqual(util.filename_from_disposition(raw_utf8), "résumé.pdf")

    def test_categories(self):
        self.assertEqual(util.category_for("x.tar.gz"), ("archive", "Archives"))
        self.assertEqual(util.category_for("noext", "video/mp4"), ("video", "Videos"))
        self.assertEqual(util.category_for("data.bin"), ("other", "Generique"))

    def test_link_lists_read_like_the_extension_reads_them(self):
        # Les mêmes cas que tests/lib.test.mjs : les deux lecteurs de listes doivent s'accorder.
        cases = json.loads((Path(__file__).parent / "linklist_cases.json").read_text(encoding="utf-8"))
        for case in cases:
            with self.subTest(case["name"]):
                self.assertEqual(aria2.parse_list(case["text"]), case["expect"])

    def test_parse_links(self):
        message = http.client.HTTPMessage()
        message["Link"] = ('<https://a.example/f.iso>; rel=duplicate; pri=1; geo=fr, '
                           '<f.iso.meta4>; rel="describedby"; type="application/metalink4+xml"; title="a, \\"b\\""')
        message["Link"] = "<//c.example/f.iso>;rel=duplicate;pri=2"
        message["Link"] = "pas un lien"
        self.assertEqual(util.parse_links(message, "https://d.example/pub/f.iso"), [
            ("https://a.example/f.iso", {"rel": "duplicate", "pri": "1", "geo": "fr"}),
            ("https://d.example/pub/f.iso.meta4",
             {"rel": "describedby", "type": "application/metalink4+xml", "title": 'a, "b"'}),
            ("https://c.example/f.iso", {"rel": "duplicate", "pri": "2"}),
        ])
        self.assertEqual(util.parse_links(http.client.HTTPMessage(), "https://d.example/"), [])

    def test_plan_segments(self):
        segments = httpdl.plan_segments(10 * 1024 * 1024 + 3, 8)
        self.assertEqual(len(segments), 8)
        self.assertEqual(segments[0].start, 0)
        self.assertEqual(segments[-1].end, 10 * 1024 * 1024 + 2)
        for a, b in zip(segments, segments[1:]):
            self.assertEqual(a.end + 1, b.start)
        self.assertEqual(len(httpdl.plan_segments(500, 8)), 1)
        self.assertEqual(httpdl.plan_segments(0, 8), [])


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
