#!/usr/bin/env python3
"""Testes da troca de perfil com cancelamento de download (media-agent).

Rodam sem rede: `arr_request`/`arr_key` sao mockados e o banco de packs e
isolado em diretorio temporario.

    cd deploy/raspberry/media-agent
    python3 -m unittest test_arr_profile -v
"""

import json
import os
import shutil
import tempfile
import unittest

import media_agent as ma


class FakeArr:
    """Mocka arr_request: registra chamadas e devolve respostas prontas."""

    def __init__(self, movie=None, series=None, queue=None):
        self.calls = []
        self.movie = movie if movie is not None else {
            "id": 1, "qualityProfileId": 7, "title": "Movie",
        }
        self.series = series if series is not None else {
            "id": 2, "tvdbId": 100, "qualityProfileId": 7,
            "seriesType": "standard", "title": "Series",
        }
        self.queue = queue if queue is not None else {"records": []}

    def __call__(self, base, key, path, method="GET", payload=None, timeout=90):
        self.calls.append((method, path, payload))
        if method == "GET" and "/api/v3/movie/" in path:
            return self.movie
        if method == "GET" and "/api/v3/series/" in path:
            return self.series
        if method == "GET" and path.startswith("/api/v3/queue"):
            return self.queue
        if method == "DELETE" and path.startswith("/api/v3/queue/"):
            return {}
        if method == "PUT":
            if isinstance(payload, dict):
                self.movie.update(payload)
                self.series.update(payload)
            return payload
        if method == "POST" and path == "/api/v3/command":
            return {"id": 55}
        raise AssertionError(f"unexpected call: {method} {path}")

    def methods(self):
        return [(method, path) for method, path, _ in self.calls]

    def payloads(self, method):
        return [payload for m, _, payload in self.calls if m == method]


class TargetProfileTests(unittest.TestCase):
    def test_movie_dublado(self):
        item = {"qualityProfileId": 7}
        self.assertEqual(ma._arr_target_profile("movie", item, "dublado"), 8)

    def test_movie_anime_dublado(self):
        item = {"qualityProfileId": 9}
        self.assertEqual(ma._arr_target_profile("movie", item, "dublado"), 10)

    def test_movie_legendado(self):
        item = {"qualityProfileId": 8}
        self.assertEqual(ma._arr_target_profile("movie", item, "legendado"), 7)

    def test_movie_anime_legendado(self):
        item = {"qualityProfileId": 10}
        self.assertEqual(ma._arr_target_profile("movie", item, "legendado"), 9)

    def test_series_dublado(self):
        item = {"qualityProfileId": 7, "seriesType": "standard"}
        self.assertEqual(ma._arr_target_profile("series", item, "dublado"), 9)

    def test_series_anime_por_series_type(self):
        item = {"qualityProfileId": 7, "seriesType": "anime"}
        self.assertEqual(ma._arr_target_profile("series", item, "dublado"), 10)

    def test_series_anime_por_pasta(self):
        item = {"qualityProfileId": 7, "rootFolderPath": "/data/animes/One Piece"}
        self.assertEqual(ma._arr_target_profile("series", item, "legendado"), 8)

    def test_series_anime_por_perfil_atual(self):
        item = {"qualityProfileId": 8}
        self.assertEqual(ma._arr_target_profile("series", item, "dublado"), 10)

    def test_id_explicito_passa(self):
        item = {"qualityProfileId": 7}
        self.assertEqual(ma._arr_target_profile("movie", item, 10), 10)
        self.assertEqual(ma._arr_target_profile("movie", item, "9"), 9)

    def test_none_nao_muda_perfil(self):
        item = {"qualityProfileId": 7}
        self.assertIsNone(ma._arr_target_profile("movie", item, None))

    def test_nome_desconhecido_ere(self):
        item = {"qualityProfileId": 7}
        with self.assertRaises(ValueError):
            ma._arr_target_profile("movie", item, "ingles")


class ArrSearchTests(unittest.TestCase):
    def setUp(self):
        self._old_request, self._old_key = ma.arr_request, ma.arr_key
        self.fake = FakeArr(queue={"records": [
            {"id": 11, "movieId": 1, "status": "downloading"},
            {"id": 12, "movieId": 1, "status": "queued"},
            {"id": 13, "movieId": 99, "status": "downloading"},
        ]})
        ma.arr_request = self.fake
        ma.arr_key = lambda config: "fake-key"

    def tearDown(self):
        ma.arr_request, ma.arr_key = self._old_request, self._old_key

    def test_movie_troca_perfil_cancela_e_busca(self):
        result = ma.arr_search("movie", 1, profile="dublado", cancel=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 8)
        self.assertEqual(result["cancelled"], 2)
        self.assertIn(
            ("DELETE", "/api/v3/queue/11?removeFromClient=true&addToBlacklist=false"),
            self.fake.methods(),
        )
        self.assertIn(
            ("DELETE", "/api/v3/queue/12?removeFromClient=true&addToBlacklist=false"),
            self.fake.methods(),
        )
        self.assertNotIn(
            ("DELETE", "/api/v3/queue/13?removeFromClient=true&addToBlacklist=false"),
            self.fake.methods(),
        )
        puts = self.fake.payloads("PUT")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["qualityProfileId"], 8)
        commands = self.fake.payloads("POST")
        self.assertEqual(commands[0], {"name": "MoviesSearch", "movieIds": [1]})

    def test_movie_sem_cancel_nao_deleta_nada(self):
        result = ma.arr_search("movie", 1, profile="dublado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["cancelled"], 0)
        self.assertFalse(any(method == "DELETE" for method, _ in self.fake.methods()))

    def test_mesmo_perfil_nao_da_put(self):
        self.fake.movie["qualityProfileId"] = 8
        result = ma.arr_search("movie", 1, profile="dublado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 8)
        self.assertFalse(any(method == "PUT" for method, _ in self.fake.methods()))

    def test_sem_perfil_so_busca(self):
        result = ma.arr_search("movie", 1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 7)
        self.assertFalse(any(
            method in ("PUT", "DELETE") for method, _ in self.fake.methods()
        ))

    def test_arr_switch_legado_vira_legendado(self):
        result = ma.arr_switch("movie", 1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 7)

    def test_perfil_como_id_em_texto(self):
        result = ma.arr_search("movie", 1, profile="8")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 8)

    def test_kind_invalido(self):
        result = ma.arr_search("anime", 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "kind invalido")

    def test_perfil_invalido_vira_erro(self):
        result = ma.arr_search("movie", 1, profile="ingles")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "perfil invalido")

    def test_id_invalido(self):
        result = ma.arr_search("movie", "abc")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "id invalido")


class PackDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arr-profile-test-")
        self._old_dir, self._old_db = ma.STATE_DIR, ma.STATE_DB
        ma.STATE_DIR = self.tmp
        ma.STATE_DB = os.path.join(self.tmp, "requests.db")
        ma._pack_episode_cache.clear()
        ma._pack_release_cache.clear()
        ma._db_init()

    def tearDown(self):
        ma.STATE_DIR, ma.STATE_DB = self._old_dir, self._old_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _job(self, key, tvdb_id, status="queued", attempts=0, **extra):
        record = {
            "key": key,
            "tvdb_id": tvdb_id,
            "series_id": 2,
            "season": int(key.rsplit(":s", 1)[1]),
            "status": status,
            "attempts": attempts,
            "max_attempts": 3,
            "created_at": ma._now_iso(),
            "meta": {"title": "Series"},
        }
        record.update(extra)
        return ma._pack_job_upsert(record)


class SeriesSwitchTests(PackDbCase):
    def setUp(self):
        super().setUp()
        self._old_request, self._old_key = ma.arr_request, ma.arr_key
        self.fake = FakeArr()
        ma.arr_request = self.fake
        ma.arr_key = lambda config: "fake-key"

    def tearDown(self):
        ma.arr_request, ma.arr_key = self._old_request, self._old_key
        super().tearDown()

    def test_trocar_perfil_serie_reenfileira_packs(self):
        self._job("tvdb:100:s1", 100, status="downloading", attempts=2,
                  release_title="pack-antigo", release_guid="guid-antigo")
        self._job("tvdb:100:s2", 100, status="complete")
        self._job("tvdb:999:s1", 999, status="no_pack", attempts=3)
        ma._pack_release_cache[(2, 1)] = [{"guid": "velho"}]
        result = ma.arr_search("series", 2, profile="dublado", cancel=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 9)
        s1 = ma._pack_job_get("tvdb:100:s1")
        self.assertEqual(s1["status"], "queued")
        self.assertEqual(s1["attempts"], 0)
        self.assertEqual(s1["profile_id"], 9)
        self.assertIsNone(s1["release_title"])
        self.assertIsNone(s1["release_guid"])
        s2 = ma._pack_job_get("tvdb:100:s2")
        self.assertEqual(s2["status"], "complete")
        other = ma._pack_job_get("tvdb:999:s1")
        self.assertEqual(other["status"], "no_pack")
        self.assertEqual(other["attempts"], 3)
        self.assertNotIn((2, 1), ma._pack_release_cache)

    def test_pack_waiting_finale_nao_muda(self):
        self._job("tvdb:100:s3", 100, status="waiting_finale")
        result = ma.arr_search("series", 2, profile="dublado")
        self.assertTrue(result["ok"], result)
        job = ma._pack_job_get("tvdb:100:s3")
        self.assertEqual(job["status"], "waiting_finale")

    def test_serie_anime_usa_perfil_10(self):
        self.fake.series["seriesType"] = "anime"
        self.fake.series["qualityProfileId"] = 8
        result = ma.arr_search("series", 2, profile="dublado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 10)


class QuarantineFakeArr:
    """Mocka arr_request para a troca de perfil com quarentena."""

    PROFILES = [
        {"id": 7, "name": "Legendado"},
        {"id": 8, "name": "Dublado"},
        {"id": 9, "name": "Dublado"},
    ]

    def __init__(self, movie_path=None, episode_path=None,
                 movie_profile=7, series_profile=7):
        self.calls = []
        self.movie = {
            "id": 1, "qualityProfileId": movie_profile, "title": "Movie",
            "hasFile": bool(movie_path),
        }
        self.series = {
            "id": 2, "tvdbId": 100, "qualityProfileId": series_profile,
            "seriesType": "standard", "title": "Series",
            "statistics": {"episodeFileCount": 1 if episode_path else 0},
        }
        self.movie_path = movie_path
        self.episode_path = episode_path
        self.movie_has_file = bool(movie_path)
        self.series_has_file = bool(episode_path)

    def __call__(self, base, key, path, method="GET", payload=None, timeout=90):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/api/v3/qualityprofile":
            return self.PROFILES
        if method == "GET" and path.startswith("/api/v3/moviefile"):
            return [{"id": 5, "path": self.movie_path}] if self.movie_has_file else []
        if method == "GET" and path.startswith("/api/v3/episodefile"):
            return [{"id": 6, "path": self.episode_path}] if self.series_has_file else []
        if method == "GET" and path.startswith("/api/v3/queue"):
            return {"records": []}
        if method == "GET" and path == "/api/v3/movie/1":
            return self.movie
        if method == "GET" and path == "/api/v3/series/2":
            return self.series
        if method == "PUT":
            if "/api/v3/movie/" in path:
                self.movie.update(payload)
                return payload
            self.series.update(payload)
            return payload
        if method == "POST" and path == "/api/v3/command":
            name = (payload or {}).get("name")
            if name == "RescanMovie":
                self.movie_has_file = False
                self.movie["hasFile"] = False
            elif name == "RescanSeries":
                self.series_has_file = False
                self.series["statistics"] = {"episodeFileCount": 0}
            return {"id": 55}
        raise AssertionError(f"unexpected call: {method} {path}")

    def commands(self):
        return [
            payload for method, path, payload in self.calls
            if method == "POST" and path == "/api/v3/command"
        ]


class QuarantineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quarantine-test-")
        self._old_request, self._old_key = ma.arr_request, ma.arr_key
        self._old_root = ma.MEDIA_QUARANTINE_ROOT
        ma.MEDIA_QUARANTINE_ROOT = self.tmp
        ma.arr_key = lambda config: "fake-key"
        ma._quality_profiles_cache.clear()

    def tearDown(self):
        ma.arr_request, ma.arr_key = self._old_request, self._old_key
        ma.MEDIA_QUARANTINE_ROOT = self._old_root
        ma._quality_profiles_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _file(self, rel, content="video"):
        path = os.path.join(self.tmp, "library", rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content.encode())
        return path


class MovieQuarantineTests(QuarantineCase):
    def test_troca_com_arquivo_move_para_quarentena(self):
        path = self._file("movies/Movie (2020)/Movie.mkv", "legendado")
        fake = QuarantineFakeArr(movie_path=path)
        ma.arr_request = fake
        result = ma.arr_search("movie", 1, profile="dublado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 8)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["command"], 55)
        self.assertFalse(os.path.exists(path))
        qdir = os.path.join(self.tmp, "movie", "1")
        stored = os.path.join(qdir, "Legendado__Movie.mkv")
        self.assertTrue(os.path.isfile(stored))
        with open(os.path.join(qdir, "index.json"), encoding="utf-8") as handle:
            index = json.load(handle)
        entry = index["Legendado__Movie.mkv"]
        self.assertEqual(entry["orig_path"], path)
        self.assertEqual(entry["tag"], "Legendado")
        self.assertIsInstance(entry["moved_at"], float)
        self.assertEqual(ma._quarantine_tags("movie", 1), {"Legendado"})
        self.assertEqual(fake.commands(), [
            {"name": "RescanMovie", "movieIds": [1]},
            {"name": "MoviesSearch", "movieIds": [1]},
        ])

    def test_biblioteca_vazia_restaura_quarentena_do_destino(self):
        path = self._file("movies/Movie (2020)/Movie.mkv", "legendado")
        stored = ma._quarantine_store("movie", 1, path, "Legendado")
        self.assertTrue(os.path.isfile(stored))
        fake = QuarantineFakeArr(movie_path=None, movie_profile=8)
        ma.arr_request = fake
        result = ma.arr_search("movie", 1, profile="legendado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 7)
        self.assertEqual(result["quarantined"], 0)
        self.assertEqual(result["restored"], 1)
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "legendado")
        self.assertFalse(os.path.exists(stored))
        self.assertEqual(ma._quarantine_index("movie", 1), {})
        self.assertEqual(ma._quarantine_tags("movie", 1), set())
        self.assertEqual(fake.commands(), [
            {"name": "RescanMovie", "movieIds": [1]},
            {"name": "MoviesSearch", "movieIds": [1]},
        ])

    def test_quarentena_de_outro_perfil_nao_restaura(self):
        path = self._file("movies/Movie (2020)/Movie.mkv", "dublado")
        ma._quarantine_store("movie", 1, path, "Dublado")
        fake = QuarantineFakeArr(movie_path=None, movie_profile=8)
        ma.arr_request = fake
        result = ma.arr_search("movie", 1, profile="legendado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["restored"], 0)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(fake.commands(), [
            {"name": "MoviesSearch", "movieIds": [1]},
        ])

    def test_mesmo_perfil_nao_move_nem_rescan(self):
        path = self._file("movies/Movie (2020)/Movie.mkv", "legendado")
        fake = QuarantineFakeArr(movie_path=path, movie_profile=8)
        ma.arr_request = fake
        result = ma.arr_search("movie", 1, profile="dublado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["quarantined"], 0)
        self.assertEqual(result["restored"], 0)
        self.assertTrue(os.path.isfile(path))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "movie")))
        self.assertEqual(fake.commands(), [
            {"name": "MoviesSearch", "movieIds": [1]},
        ])
        self.assertFalse(any(
            method == "PUT" or path.startswith("/api/v3/moviefile")
            or path.startswith("/api/v3/qualityprofile")
            for method, path, _ in fake.calls
        ))


class SeriesQuarantineTests(PackDbCase):
    def setUp(self):
        super().setUp()
        self.qroot = tempfile.mkdtemp(prefix="quarantine-test-")
        self._old_request, self._old_key = ma.arr_request, ma.arr_key
        self._old_root = ma.MEDIA_QUARANTINE_ROOT
        ma.MEDIA_QUARANTINE_ROOT = self.qroot
        ma.arr_key = lambda config: "fake-key"
        ma._quality_profiles_cache.clear()

    def tearDown(self):
        ma.arr_request, ma.arr_key = self._old_request, self._old_key
        ma.MEDIA_QUARANTINE_ROOT = self._old_root
        ma._quality_profiles_cache.clear()
        shutil.rmtree(self.qroot, ignore_errors=True)
        super().tearDown()

    def test_serie_troca_move_episodios(self):
        path = os.path.join(self.qroot, "library", "Series", "Season 1", "S01E01.mkv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"ep")
        fake = QuarantineFakeArr(episode_path=path)
        ma.arr_request = fake
        result = ma.arr_search("series", 2, profile="dublado")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["profile"], 9)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["restored"], 0)
        self.assertFalse(os.path.exists(path))
        stored = os.path.join(self.qroot, "series", "2", "Legendado__S01E01.mkv")
        self.assertTrue(os.path.isfile(stored))
        self.assertEqual(ma._quarantine_tags("series", 2), {"Legendado"})
        self.assertEqual(fake.commands(), [
            {"name": "RescanSeries", "seriesId": 2},
            {"name": "SeriesSearch", "seriesId": 2},
        ])


if __name__ == "__main__":
    unittest.main()