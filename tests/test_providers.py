from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import get_settings
from dwmb.db.models import Entity, MediaAsset, SourceRecord
from dwmb.db.session import get_sessionmaker
from dwmb.providers import base as provider_base
from dwmb.providers.base import Provider, ProviderError, parse_retry_after
from dwmb.providers.books import GoogleBooksProvider, OpenLibraryProvider
from dwmb.providers.deezer import DeezerCoverProvider, DeezerProvider
from dwmb.providers.discogs import DiscogsProvider
from dwmb.providers.itunes import ItunesProvider
from dwmb.providers.musicbrainz import MusicBrainzProvider
from dwmb.providers.tmdb import TmdbProvider
from dwmb.schemas import EntityCreate, ExternalIdInput
from dwmb.services import enrichment
from dwmb.services import entities as entity_service
from dwmb.services.entities import get_entity_detail
from dwmb.services.jobs import claim_next_job, execute_job

PNG_BYTES = io.BytesIO()
Image.new("RGB", (60, 90), (25, 120, 200)).save(PNG_BYTES, "PNG")
PNG_DATA = PNG_BYTES.getvalue()


def _json(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, content=json.dumps(payload).encode(), headers={"content-type": "application/json"}
    )


def _image() -> httpx.Response:
    return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})


MOVIE = {
    "id": 27205,
    "title": "Начало",
    "original_title": "Inception",
    "original_language": "en",
    "overview": "Кобб — талантливый вор, крадущий идеи.",
    "release_date": "2010-07-15",
    "poster_path": "/poster.jpg",
    "vote_average": 8.4,
    "vote_count": 36000,
    "runtime": 148,
    "genres": [{"name": "Боевик"}, {"name": "Фантастика"}],
    "keywords": {
        "keywords": [
            {"id": 1, "name": "dreams"},
            {"id": 2, "name": "heist"},
        ]
    },
    "production_countries": [{"name": "США"}, {"name": "Великобритания"}],
    "spoken_languages": [{"english_name": "English"}],
    "production_companies": [{"name": "Warner Bros."}],
    "external_ids": {"imdb_id": "tt1375666"},
    "alternative_titles": {"titles": [{"title": "Inception", "iso_3166_1": "US"}]},
    "credits": {
        "crew": [
            {
                "id": 525,
                "name": "Кристофер Нолан",
                "department": "Directing",
                "job": "Director",
                "profile_path": "/nolan.jpg",
            },
            {
                "id": 525,
                "name": "Кристофер Нолан",
                "department": "Writing",
                "job": "Writer",
                "profile_path": "/nolan.jpg",
            },
        ],
        "cast": [
            {
                "id": 6193,
                "name": "Леонардо ДиКаприо",
                "character": "Дом Кобб",
                "order": 0,
                "profile_path": "/leo.jpg",
            },
            {
                "id": 24045,
                "name": "Джозеф Гордон-Левитт",
                "character": "Артур",
                "order": 1,
                "profile_path": "/joseph.jpg",
            },
        ],
    },
}

TV = {
    "id": 1396,
    "name": "Во все тяжкие",
    "original_name": "Breaking Bad",
    "original_language": "en",
    "overview": "Учитель химии становится наркобароном.",
    "first_air_date": "2008-01-20",
    "last_air_date": "2013-09-29",
    "status": "Ended",
    "poster_path": "/tv.jpg",
    "vote_average": 8.9,
    "vote_count": 14000,
    "number_of_seasons": 5,
    "number_of_episodes": 62,
    "episode_run_time": [47],
    "genres": [{"name": "Драма"}, {"name": "Криминал"}],
    "keywords": {"results": [{"id": 3, "name": "drug dealer"}, {"id": 4, "name": "cancer"}]},
    "origin_country": ["US"],
    "spoken_languages": [{"english_name": "English"}],
    "networks": [{"name": "AMC"}],
    "external_ids": {"imdb_id": "tt0903747"},
    "alternative_titles": {"results": []},
    "created_by": [{"id": 66633, "name": "Винс Гиллиган"}],
    "credits": {
        "crew": [],
        "cast": [{"id": 17419, "name": "Брайан Крэнстон", "character": "Уолтер Уайт", "order": 0}],
    },
    "seasons": [
        {
            "season_number": 1,
            "name": "Сезон 1",
            "air_date": "2008-01-20",
            "poster_path": "/season1.jpg",
            "episode_count": 7,
        },
        {
            "season_number": 2,
            "name": "Сезон 2",
            "air_date": "2009-03-08",
            "poster_path": "/season2.jpg",
            "episode_count": 13,
        },
    ],
}


def mock_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    path = request.url.path
    if host == "image.tmdb.org":
        return _image()
    if host == "api.themoviedb.org":
        if path == "/3/search/movie":
            query = request.url.params.get("query", "")
            if "Ничего" in query:
                return _json({"page": 1, "results": []})
            return _json({"page": 1, "results": [MOVIE]})
        if path == "/3/search/tv":
            return _json({"page": 1, "results": [TV]})
        if path == "/3/search/collection":
            query = request.url.params.get("query", "")
            if "Моана" not in query and "Moana" not in query:
                return _json({"page": 1, "results": []})
            return _json(
                {
                    "page": 1,
                    "results": [
                        {
                            "id": 10,
                            "name": "Моана. Коллекция",
                            "poster_path": "/moana-collection.jpg",
                            "backdrop_path": "/moana-backdrop.jpg",
                        }
                    ],
                }
            )
        if path == "/3/collection/10":
            return _json(
                {
                    "id": 10,
                    "name": "Моана. Коллекция",
                    "overview": "История Моаны и её друзей.",
                    "poster_path": "/moana-collection.jpg",
                    "parts": [
                        {
                            "id": 1,
                            "title": "Моана",
                            "original_title": "Moana",
                            "release_date": "2016-11-23",
                            "overview": "Первое путешествие Моаны.",
                            "poster_path": "/moana1.jpg",
                        },
                        {
                            "id": 2,
                            "title": "Моана 2",
                            "original_title": "Moana 2",
                            "release_date": "2024-11-27",
                            "overview": "Новое путешествие.",
                            "poster_path": "/moana2.jpg",
                        },
                        {
                            "id": 1647287,
                            "title": "Моана 3",
                            "original_title": "Moana 3",
                            "release_date": "",
                            "overview": "Заглушка без даты.",
                            "poster_path": None,
                        },
                    ],
                }
            )
        if path == "/3/movie/27205":
            return _json(MOVIE)
        if path == "/3/movie/27205/images":
            return _json(
                {
                    "id": 27205,
                    "posters": [
                        {
                            "file_path": "/poster.jpg",
                            "width": 2000,
                            "height": 3000,
                            "iso_639_1": "en",
                            "vote_average": 8.5,
                            "vote_count": 100,
                        },
                        {
                            "file_path": "/gallery-small.jpg",
                            "width": 500,
                            "height": 750,
                            "iso_639_1": None,
                            "vote_average": 7.0,
                            "vote_count": 5,
                        },
                        {
                            "file_path": "/gallery-best.jpg",
                            "width": 1000,
                            "height": 1500,
                            "iso_639_1": "ru",
                            "vote_average": 9.2,
                            "vote_count": 50,
                        },
                    ],
                }
            )
        if path == "/3/movie/999":
            return _json({"status_message": "Not found"}, status=404)
        if path == "/3/tv/1396":
            return _json(TV)
        if path == "/3/tv/1396/images":
            return _json(
                {
                    "id": 1396,
                    "posters": [
                        {
                            "file_path": "/tv-gallery.jpg",
                            "width": 1000,
                            "height": 1500,
                            "iso_639_1": "en",
                            "vote_average": 8.8,
                            "vote_count": 15,
                        }
                    ],
                }
            )
        if path == "/3/tv/1396/season/1/episode/1/images":
            return _json(
                {
                    "id": 62085,
                    "stills": [
                        {
                            "file_path": "/still-gallery.jpg",
                            "width": 1920,
                            "height": 1080,
                            "iso_639_1": None,
                            "vote_average": 9.0,
                            "vote_count": 4,
                        }
                    ],
                }
            )
        if path == "/3/collection/10/images":
            return _json({"status_message": "Not found"}, status=404)
        if path == "/3/tv/1396/season/1":
            return _json(
                {
                    "name": "Сезон 1",
                    "overview": "Первый сезон.",
                    "air_date": "2008-01-20",
                    "poster_path": "/season1.jpg",
                    "credits": {
                        "crew": [
                            {
                                "id": 66633,
                                "name": "Винс Гиллиган",
                                "department": "Writing",
                                "job": "Writer",
                            }
                        ],
                        "cast": [
                            {
                                "id": 17419,
                                "name": "Брайан Крэнстон",
                                "character": "Уолтер Уайт",
                            }
                        ],
                    },
                    "episodes": [
                        {
                            "episode_number": 1,
                            "name": "Пилот",
                            "overview": "Первый эпизод",
                            "air_date": "2008-01-20",
                            "runtime": 58,
                            "still_path": "/still1.jpg",
                        },
                        {
                            "episode_number": 2,
                            "name": "Кот в мешке",
                            "overview": "Второй эпизод",
                            "air_date": "2008-01-27",
                            "runtime": 48,
                            "still_path": None,
                        },
                    ],
                }
            )
        return _json({"status_message": "unexpected"}, status=500)
    if host == "coverartarchive.org":
        if path == "/release/rel-1":
            return _json(
                {
                    "images": [
                        {
                            "front": True,
                            "image": "https://coverartarchive.org/release/rel-1/front-1200.jpg",
                            "thumbnails": {"500": "https://coverartarchive.org/release/rel-1/front-500"},
                            "types": ["Front"],
                        },
                        {
                            "front": False,
                            "image": "https://coverartarchive.org/release/rel-1/back-1200.jpg",
                            "thumbnails": {"500": "https://coverartarchive.org/release/rel-1/back-500"},
                            "types": ["Back"],
                        },
                    ]
                }
            )
        if path == "/release/rel-2" or "missing" in path:
            return _json({"error": "Not found"}, status=404)
        return _image()
    if host == "api.deezer.com":
        if path == "/search/artist":
            query = request.url.params.get("q", "")
            if "Daft" in query:
                return _json(
                    {
                        "data": [
                            {
                                "id": 102,
                                "name": "Daft Punk Tribute",
                                "link": "https://www.deezer.com/artist/102",
                                "nb_fan": 10,
                                "nb_album": 1,
                                "picture_xl": "https://cdn-images.deezer.com/artist/wrong.jpg",
                            },
                            {
                                "id": 101,
                                "name": "Daft Punk",
                                "link": "https://www.deezer.com/artist/101",
                                "nb_fan": 500000,
                                "nb_album": 9,
                                "picture_xl": "https://cdn-images.deezer.com/artist/daft.jpg",
                            },
                            {
                                "id": 103,
                                "name": "daft punk",
                                "link": "https://www.deezer.com/artist/103",
                                "nb_fan": 100,
                                "nb_album": 2,
                                "picture_medium": "https://cdn-images.deezer.com/artist/small.jpg",
                            },
                        ]
                    }
                )
            if "Lumen" in query:
                return _json(
                    {
                        "data": [
                            {
                                "id": 104,
                                "name": "Lumen",
                                "link": "https://www.deezer.com/artist/104",
                                "nb_fan": 12345,
                                "nb_album": 7,
                                "picture_xl": "https://cdn-images.deezer.com/artist/lumen.jpg",
                            }
                        ]
                    }
                )
            return _json({"data": []})
        if path == "/search/track":
            query = request.url.params.get("q", "")
            if "Daft Punk" in query or "Give Life" in query:
                return _json(
                    {
                        "data": [
                            {
                                "id": 301,
                                "title": "Give Life Back to Music",
                                "duration": 265,
                                "link": "https://www.deezer.com/track/301",
                                "preview": "https://example.invalid/deezer-preview.mp3",
                                "artist": {
                                    "id": 101,
                                    "name": "Daft Punk",
                                    "link": "https://www.deezer.com/artist/101",
                                },
                                "album": {
                                    "id": 201,
                                    "title": "Random Access Memories",
                                    "cover_xl": "https://cdn-images.deezer.com/cover/ram.jpg",
                                },
                            }
                        ]
                    }
                )
            if "Тихий альбом" in query:
                return _json(
                    {
                        "data": [
                            {
                                "title": "Тихий альбом",
                                "artist": {"name": "Другой исполнитель"},
                                "album": {
                                    "title": "Чужой альбом",
                                    "cover_big": "https://cdn-images.deezer.com/cover/wrong.jpg",
                                },
                            },
                            {
                                "title": "Тихий альбом",
                                "artist": {"name": "Lumen"},
                                "album": {
                                    "title": "Тихий альбом",
                                    "cover_big": "https://cdn-images.deezer.com/cover/tihiy.jpg",
                                },
                            },
                        ]
                    }
                )
            return _json({"data": []})
        if path == "/search/album":
            query = request.url.params.get("q", "")
            if "Daft Punk" in query or "Random Access" in query:
                return _json(
                    {
                        "data": [
                            {
                                "id": 201,
                                "title": "Random Access Memories",
                                "link": "https://www.deezer.com/album/201",
                                "cover_xl": "https://cdn-images.deezer.com/cover/ram.jpg",
                                "release_date": "2013-05-17",
                                "artist": {"id": 101, "name": "Daft Punk"},
                            }
                        ]
                    }
                )
            return _json({"data": []})
        if path == "/artist/101":
            return _json(
                {
                    "id": 101,
                    "name": "Daft Punk",
                    "link": "https://www.deezer.com/artist/101",
                    "nb_album": 9,
                    "nb_fan": 500000,
                    "picture_xl": "https://cdn-images.deezer.com/artist/daft.jpg",
                }
            )
        if path == "/artist/101/albums":
            return _json(
                {
                    "data": [
                        {
                            "id": 202,
                            "title": "Discovery",
                            "link": "https://www.deezer.com/album/202",
                            "cover_xl": "https://cdn-images.deezer.com/cover/discovery.jpg",
                            "release_date": "2001-02-26",
                            "artist": {"id": 101, "name": "Daft Punk"},
                        },
                        {
                            "id": 201,
                            "title": "Random Access Memories",
                            "link": "https://www.deezer.com/album/201",
                            "cover_xl": "https://cdn-images.deezer.com/cover/ram.jpg",
                            "release_date": "2013-05-17",
                            "artist": {"id": 101, "name": "Daft Punk"},
                        },
                    ]
                }
            )
        if path == "/album/201":
            return _json(
                {
                    "id": 201,
                    "title": "Random Access Memories",
                    "link": "https://www.deezer.com/album/201",
                    "cover_xl": "https://cdn-images.deezer.com/cover/ram.jpg",
                    "release_date": "2013-05-17",
                    "label": "Columbia",
                    "nb_tracks": 2,
                    "genres": {"data": [{"id": 1, "name": "Electronic"}]},
                    "artist": {
                        "id": 101,
                        "name": "Daft Punk",
                        "link": "https://www.deezer.com/artist/101",
                    },
                    "tracks": {
                        "data": [
                            {
                                "id": 301,
                                "title": "Give Life Back to Music",
                                "duration": 265,
                                "disk_number": 1,
                                "link": "https://www.deezer.com/track/301",
                                "preview": "https://example.invalid/deezer-preview.mp3",
                            },
                            {
                                "id": 302,
                                "title": "The Game of Love",
                                "duration": 322,
                                "disk_number": 1,
                                "link": "https://www.deezer.com/track/302",
                            },
                        ]
                    },
                }
            )
        if path == "/track/301":
            return _json(
                {
                    "id": 301,
                    "title": "Give Life Back to Music",
                    "duration": 265,
                    "link": "https://www.deezer.com/track/301",
                    "preview": "https://example.invalid/deezer-preview.mp3",
                    "release_date": "2013-05-17",
                    "artist": {
                        "id": 101,
                        "name": "Daft Punk",
                        "link": "https://www.deezer.com/artist/101",
                    },
                    "album": {
                        "id": 201,
                        "title": "Random Access Memories",
                        "cover_xl": "https://cdn-images.deezer.com/cover/ram.jpg",
                    },
                }
            )
        return _json({"error": "unexpected"}, status=404)
    if host == "cdn-images.deezer.com":
        return _image()
    if host == "itunes.apple.com":
        if path == "/search":
            term = request.url.params.get("term", "")
            if request.url.params.get("entity") == "musicArtist":
                if "Lumen" in term:
                    return _json(
                        {
                            "resultCount": 1,
                            "results": [
                                {
                                    "wrapperType": "artist",
                                    "artistType": "Artist",
                                    "artistId": 555,
                                    "artistName": "Lumen",
                                    "artistLinkUrl": "https://music.apple.com/ru/artist/lumen/555",
                                    "primaryGenreName": "Rock",
                                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/artist/100x100bb.jpg",
                                }
                            ],
                        }
                    )
                if "Daft" in term:
                    return _json(
                        {
                            "resultCount": 1,
                            "results": [
                                {
                                    "wrapperType": "artist",
                                    "artistType": "Artist",
                                    "artistId": 666,
                                    "artistName": "Daft Punk",
                                    "artistLinkUrl": "https://music.apple.com/ru/artist/daft-punk/666",
                                    "primaryGenreName": "Electronic",
                                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/artist/100x100bb.jpg",
                                }
                            ],
                        }
                    )
                return _json({"resultCount": 0, "results": []})
            if request.url.params.get("media") == "music":
                if "C4" in term:
                    return _json(
                        {
                            "resultCount": 1,
                            "results": [
                                {
                                    "trackName": "C-4",
                                    "artistName": "Lumen",
                                    "collectionName": "Три пути",
                                    "releaseDate": "2004-08-17T07:00:00Z",
                                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/100x100bb.jpg",
                                }
                            ],
                        }
                    )
                return _json({"resultCount": 0, "results": []})
            if request.url.params.get("entity") == "album":
                if "Daft" in term or "Random Access" in term:
                    return _json(
                        {
                            "resultCount": 1,
                            "results": [
                                {
                                    "wrapperType": "collection",
                                    "collectionType": "Album",
                                    "artistId": 666,
                                    "collectionId": 201,
                                    "artistName": "Daft Punk",
                                    "collectionName": "Random Access Memories",
                                    "releaseDate": "2013-05-17T07:00:00Z",
                                    "trackCount": 2,
                                    "primaryGenreName": "Electronic",
                                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                                    "collectionViewUrl": "https://music.apple.com/ru/album/random-access-memories/201?uo=4",
                                }
                            ],
                        }
                    )
                return _json({"resultCount": 0, "results": []})
            if request.url.params.get("entity") == "song":
                if "Daft" in term or "Give Life" in term:
                    return _json(
                        {
                            "resultCount": 1,
                            "results": [
                                {
                                    "wrapperType": "track",
                                    "trackId": 301,
                                    "trackName": "Give Life Back to Music",
                                    "artistId": 666,
                                    "artistName": "Daft Punk",
                                    "artistViewUrl": "https://music.apple.com/ru/artist/daft-punk/666",
                                    "collectionId": 201,
                                    "collectionName": "Random Access Memories",
                                    "trackNumber": 1,
                                    "discNumber": 1,
                                    "trackTimeMillis": 265000,
                                    "releaseDate": "2013-05-17T07:00:00Z",
                                    "primaryGenreName": "Electronic",
                                    "previewUrl": "https://example.invalid/itunes-preview.m4a",
                                    "trackViewUrl": "https://music.apple.com/ru/album/201?i=301&uo=4",
                                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                                }
                            ],
                        }
                    )
                return _json({"resultCount": 0, "results": []})
            if "Не сейчас" not in term:
                return _json({"resultCount": 0, "results": []})
            return _json(
                {
                    "resultCount": 1,
                    "results": [
                        {
                            "wrapperType": "track",
                            "kind": "music-video",
                            "trackId": 1516825825,
                            "trackName": "Не сейчас!",
                            "artistId": 555,
                            "artistName": "Lumen",
                            "artistViewUrl": "https://music.apple.com/ru/artist/lumen/555",
                            "collectionId": 777,
                            "collectionName": "Клипы Lumen",
                            "trackViewUrl": "https://music.apple.com/ru/video/1516825825",
                            "previewUrl": "https://example.invalid/preview.mp4",
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/100x100bb.jpg",
                            "releaseDate": "2020-06-08T07:00:00Z",
                            "primaryGenreName": "Rock",
                            "trackTimeMillis": 218323,
                        }
                    ],
                }
            )
        if path == "/lookup":
            item_id = request.url.params.get("id")
            if item_id == "555" and request.url.params.get("entity") == "album":
                return _json(
                    {
                        "resultCount": 3,
                        "results": [
                            {
                                "wrapperType": "artist",
                                "artistType": "Artist",
                                "artistId": 555,
                                "artistName": "Lumen",
                            },
                            {
                                "wrapperType": "collection",
                                "collectionType": "Album",
                                "artistId": 555,
                                "collectionId": 201,
                                "artistName": "Lumen",
                                "collectionName": "Три пути",
                                "releaseDate": "2004-08-17T07:00:00Z",
                                "trackCount": 1,
                                "primaryGenreName": "Rock",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                                "collectionViewUrl": "https://music.apple.com/ru/album/201?uo=4",
                            },
                        ],
                    }
                )
            if item_id == "201":
                return _json(
                    {
                        "resultCount": 3,
                        "results": [
                            {
                                "wrapperType": "collection",
                                "collectionType": "Album",
                                "artistId": 666,
                                "collectionId": 201,
                                "artistName": "Daft Punk",
                                "collectionName": "Random Access Memories",
                                "releaseDate": "2013-05-17T07:00:00Z",
                                "trackCount": 2,
                                "primaryGenreName": "Electronic",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                                "collectionViewUrl": "https://music.apple.com/ru/album/201?uo=4",
                            },
                            {
                                "wrapperType": "track",
                                "trackId": 301,
                                "trackName": "Give Life Back to Music",
                                "artistId": 666,
                                "artistName": "Daft Punk",
                                "collectionId": 201,
                                "collectionName": "Random Access Memories",
                                "trackNumber": 1,
                                "discNumber": 1,
                                "trackTimeMillis": 265000,
                                "releaseDate": "2013-05-17T07:00:00Z",
                                "primaryGenreName": "Electronic",
                                "previewUrl": "https://example.invalid/itunes-preview.m4a",
                                "trackViewUrl": "https://music.apple.com/ru/album/201?i=301&uo=4",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                            },
                            {
                                "wrapperType": "track",
                                "trackId": 302,
                                "trackName": "The Game of Love",
                                "artistId": 666,
                                "artistName": "Daft Punk",
                                "collectionId": 201,
                                "collectionName": "Random Access Memories",
                                "trackNumber": 2,
                                "discNumber": 1,
                                "trackTimeMillis": 322000,
                                "releaseDate": "2013-05-17T07:00:00Z",
                                "primaryGenreName": "Electronic",
                                "trackViewUrl": "https://music.apple.com/ru/album/201?i=302&uo=4",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                            },
                        ],
                    }
                )
            if item_id == "301":
                return _json(
                    {
                        "resultCount": 1,
                        "results": [
                            {
                                "wrapperType": "track",
                                "trackId": 301,
                                "trackName": "Give Life Back to Music",
                                "artistId": 666,
                                "artistName": "Daft Punk",
                                "collectionId": 201,
                                "collectionName": "Random Access Memories",
                                "trackNumber": 1,
                                "discNumber": 1,
                                "trackTimeMillis": 265000,
                                "releaseDate": "2013-05-17T07:00:00Z",
                                "primaryGenreName": "Electronic",
                                "previewUrl": "https://example.invalid/itunes-preview.m4a",
                                "trackViewUrl": "https://music.apple.com/ru/album/201?i=301&uo=4",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/ram/100x100bb.jpg",
                            }
                        ],
                    }
                )
            if item_id == "555" and request.url.params.get("entity") == "musicArtist":
                return _json(
                    {
                        "resultCount": 1,
                        "results": [
                            {
                                "wrapperType": "artist",
                                "artistType": "Artist",
                                "artistId": 555,
                                "artistName": "Lumen",
                                "artistLinkUrl": "https://music.apple.com/ru/artist/lumen/555",
                                "primaryGenreName": "Rock",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/artist/100x100bb.jpg",
                            }
                        ],
                    }
                )
            if item_id == "1516825825":
                return _json(
                    {
                        "resultCount": 1,
                        "results": [
                            {
                                "wrapperType": "track",
                                "kind": "music-video",
                                "trackId": 1516825825,
                                "trackName": "Не сейчас!",
                                "artistId": 555,
                                "artistName": "Lumen",
                                "artistViewUrl": "https://music.apple.com/ru/artist/lumen/555",
                                "trackViewUrl": "https://music.apple.com/ru/video/1516825825",
                                "previewUrl": "https://example.invalid/preview.mp4",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/100x100bb.jpg",
                                "releaseDate": "2020-06-08T07:00:00Z",
                                "primaryGenreName": "Rock",
                                "longDescription": "Концертный клип группы Lumen.",
                                "trackTimeMillis": 218323,
                            }
                        ],
                    }
                )
            return _json({"resultCount": 0, "results": []})
        return _json({"error": "unexpected"}, status=404)
    if host == "is1-ssl.mzstatic.com":
        return _image()
    if host == "api.discogs.com":
        if request.headers.get("authorization") != "Discogs token=test-token":
            return _json({"message": "You must authenticate to access this resource."}, status=401)
        if path == "/database/search":
            query = request.url.params.get("q", "")
            search_type = request.url.params.get("type", "")
            if "Daft" in query and search_type == "artist":
                return _json(
                    {
                        "results": [
                            {
                                "id": 100,
                                "type": "artist",
                                "title": "Daft Punk",
                                "uri": "https://www.discogs.com/artist/100-Daft-Punk",
                                "resource_url": "https://api.discogs.com/artists/100",
                                "thumb": "https://i.discogs.com/artist-thumb.jpg",
                                "cover_image": "https://i.discogs.com/artist.jpg",
                            }
                        ]
                    }
                )
            if "Daft" in query and search_type == "release":
                return _json(
                    {
                        "results": [
                            {
                                "id": 500,
                                "type": "master",
                                "title": "Daft Punk - Random Access Memories",
                                "uri": "https://www.discogs.com/Daft-Punk-Random-Access-Memories/release/500",
                                "year": 2013,
                                "format": ["CD", "Album"],
                                "thumb": "https://i.discogs.com/ram-thumb.jpg",
                                "cover_image": "https://i.discogs.com/ram.jpg",
                            }
                        ]
                    }
                )
            return _json({"results": []})
        if path == "/artists/100":
            return _json(
                {
                    "id": 100,
                    "name": "Daft Punk",
                    "profile": "Французский электронный дуэт.",
                    "namevariations": ["Daft Punk"],
                    "images": [
                        {
                            "uri": "https://i.discogs.com/artist.jpg",
                            "type": "primary",
                        }
                    ],
                    "members": [
                        {"id": 1001, "name": "Thomas Bangalter", "active": True},
                        {"id": 1002, "name": "Guy-Manuel de Homem-Christo", "active": False},
                    ],
                }
            )
        if path == "/artists/100/releases":
            return _json(
                {
                    "releases": [
                        {
                            "id": 501,
                            "type": "master",
                            "main_release": 500,
                            "title": "Random Access Memories",
                            "year": 2013,
                            "format": "CD, Album",
                            "thumb": "https://i.discogs.com/ram-thumb.jpg",
                        },
                        {
                            "id": 502,
                            "type": "release",
                            "title": "Discovery",
                            "year": 2001,
                            "format": "CD, Album",
                            "thumb": "https://i.discogs.com/discovery-thumb.jpg",
                        },
                    ]
                }
            )
        if path == "/releases/500":
            return _json(
                {
                    "id": 500,
                    "title": "Random Access Memories",
                    "released": "2013-05-17",
                    "year": 2013,
                    "genres": ["Electronic"],
                    "styles": ["House"],
                    "labels": [{"name": "Columbia"}],
                    "country": "Europe",
                    "notes": "Notes text",
                    "images": [{"uri": "https://i.discogs.com/ram.jpg", "type": "primary"}],
                    "artists": [{"id": 100, "name": "Daft Punk"}],
                    "tracklist": [
                        {"type_": "heading", "title": "Side A"},
                        {
                            "type_": "track",
                            "title": "Give Life Back to Music",
                            "duration": "4:25",
                        },
                        {
                            "type_": "track",
                            "title": "The Game of Love",
                            "duration": "5:22",
                        },
                    ],
                }
            )
        return _json({"error": "unexpected"}, status=404)
    if host == "musicbrainz.org":
        if path == "/ws/2/artist/artist-1":
            return _json(
                {
                    "id": "artist-1",
                    "name": "Daft Punk",
                    "sort-name": "Daft Punk",
                    "type": "Group",
                    "country": "FR",
                    "life-span": {"begin": "1993-01-01"},
                    "genres": [{"name": "electronic", "count": 3}],
                    "tags": [
                        {"name": "electronic", "count": 4},
                        {"name": "french house", "count": 2},
                    ],
                    "relations": [
                        {
                            "type": "member of band",
                            "direction": "backward",
                            "artist": {
                                "id": "person-1",
                                "name": "Thomas Bangalter",
                                "sort-name": "Bangalter, Thomas",
                                "type": "Person",
                            },
                            "attributes": ["guitar"],
                            "begin": "1993-01-01",
                            "ended": False,
                        },
                        {
                            "type": "member of band",
                            "direction": "backward",
                            "artist": {
                                "id": "person-2",
                                "name": "Guy-Manuel de Homem-Christo",
                                "type": "Person",
                            },
                            "attributes": ["synthesizer"],
                            "begin": "1993-01-01",
                            "ended": False,
                        },
                        {
                            "type": "member of band",
                            "direction": "backward",
                            "artist": {
                                "id": "group-other",
                                "name": "Не человек",
                                "type": "Group",
                            },
                            "attributes": [],
                        },
                        {
                            "type": "url",
                            "url": {"resource": "https://example.invalid/daft"},
                        },
                    ],
                }
            )
        if path == "/ws/2/recording/rec-1":
            return _json(
                {
                    "id": "rec-1",
                    "title": "Give Life Back to Music",
                    "length": 265000,
                    "first-release-date": "2013-05-17",
                    "artist-credit": [
                        {
                            "name": "Daft Punk",
                            "artist": {"id": "artist-1", "name": "Daft Punk", "sort-name": "Daft Punk"},
                        }
                    ],
                    "releases": [{"id": "rel-1", "title": "Random Access Memories"}],
                }
            )
        if path == "/ws/2/recording":
            return _json(
                {
                    "recordings": [
                        {
                            "id": "rec-1",
                            "title": "Give Life Back to Music",
                            "length": 265000,
                            "artist-credit": [
                                {
                                    "name": "Daft Punk",
                                    "artist": {"id": "artist-1", "name": "Daft Punk"},
                                }
                            ],
                            "releases": [{"id": "rel-1", "title": "Random Access Memories"}],
                        }
                    ]
                }
            )
        if path == "/ws/2/artist":
            return _json(
                {
                    "artists": [
                        {
                            "id": "artist-1",
                            "name": "Daft Punk",
                            "type": "Group",
                            "country": "FR",
                            "score": 100,
                        }
                    ]
                }
            )
        if path == "/ws/2/release":
            query = request.url.params.get("query", "")
            artist_param = request.url.params.get("artist", "")
            if artist_param == "artist-1" or "arid:artist-1" in query or "Daft Punk" in query:
                return _json(
                    {
                        "releases": [
                            {
                                "id": "rel-2",
                                "title": "Discovery",
                                "date": "2001-02-26",
                                "artist-credit": [
                                    {"name": "Daft Punk", "artist": {"id": "artist-1", "name": "Daft Punk"}}
                                ],
                                "release-group": {"id": "group-2", "primary-type": "Album"},
                            },
                            {
                                "id": "rel-1",
                                "title": "Random Access Memories",
                                "date": "2013-05-17",
                                "artist-credit": [
                                    {"name": "Daft Punk", "artist": {"id": "artist-1", "name": "Daft Punk"}}
                                ],
                                "release-group": {"id": "group-1", "primary-type": "Album"},
                            },
                        ]
                    }
                )
            return _json({"releases": []})
        if path == "/ws/2/release/rel-1":
            return _json(
                {
                    "id": "rel-1",
                    "title": "Random Access Memories",
                    "date": "2013-05-17",
                    "status": "Official",
                    "artist-credit": [
                        {
                            "name": "Daft Punk",
                            "artist": {"id": "artist-1", "name": "Daft Punk", "sort-name": "Daft Punk"},
                        }
                    ],
                    "release-group": {"id": "group-1", "primary-type": "Album", "secondary-types": []},
                    "genres": [{"name": "electronic", "count": 3}, {"name": "funk", "count": 1}],
                    "tags": [
                        {"name": "electronic", "count": 5},
                        {"name": "french house", "count": 2},
                        {"name": "Grammy", "count": 1},
                    ],
                    "label-info": [{"label": {"name": "Columbia"}}],
                    "media": [
                        {
                            "position": 1,
                            "tracks": [
                                {
                                    "title": "Give Life Back to Music",
                                    "number": "1",
                                    "length": 265000,
                                    "recording": {
                                        "id": "rec-1",
                                        "title": "Give Life Back to Music",
                                        "length": 265000,
                                    },
                                },
                                {
                                    "title": "The Game of Love",
                                    "number": "2",
                                    "length": 322000,
                                    "recording": {
                                        "id": "rec-2",
                                        "title": "The Game of Love",
                                        "length": 322000,
                                    },
                                },
                            ],
                        }
                    ],
                }
            )
        if path == "/ws/2/release/missing-caa":
            return _json(
                {
                    "id": "missing-caa",
                    "title": "Тихий альбом",
                    "date": "2020-01-01",
                    "status": "Official",
                    "artist-credit": [
                        {
                            "name": "Lumen",
                            "artist": {"id": "artist-lumen", "name": "Lumen", "sort-name": "Lumen"},
                        }
                    ],
                    "release-group": {"id": "group-missing", "primary-type": "Album"},
                    "genres": [{"name": "rock", "count": 1}],
                    "media": [
                        {
                            "position": 1,
                            "tracks": [
                                {
                                    "title": "Тихая песня",
                                    "number": "1",
                                    "length": 180000,
                                    "recording": {
                                        "id": "rec-quiet",
                                        "title": "Тихая песня",
                                        "length": 180000,
                                    },
                                }
                            ],
                        }
                    ],
                }
            )
        if path == "/ws/2/release/rel-2":
            return _json(
                {
                    "id": "rel-2",
                    "title": "Discovery",
                    "date": "2001-02-26",
                    "status": "Official",
                    "artist-credit": [
                        {
                            "name": "Daft Punk",
                            "artist": {"id": "artist-1", "name": "Daft Punk", "sort-name": "Daft Punk"},
                        }
                    ],
                    "release-group": {"id": "group-2", "primary-type": "Album", "secondary-types": []},
                    "genres": [{"name": "electronic", "count": 5}],
                    "label-info": [{"label": {"name": "Virgin"}}],
                    "media": [
                        {
                            "position": 1,
                            "tracks": [
                                {
                                    "title": "One More Time",
                                    "number": "1",
                                    "length": 320000,
                                    "recording": {"id": "rec-9", "title": "One More Time", "length": 320000},
                                },
                                {
                                    "title": "Give Life Back to Music",
                                    "number": "2",
                                    "length": 265000,
                                    "recording": {
                                        "id": "rec-1",
                                        "title": "Give Life Back to Music",
                                        "length": 265000,
                                    },
                                },
                            ],
                        }
                    ],
                }
            )
        return _json({"error": "unexpected"}, status=404)
    if host == "openlibrary.org":
        if path == "/search.json":
            return _json(
                {
                    "docs": [
                        {
                            "key": "/works/OL123W",
                            "title": "1984",
                            "author_name": ["Джордж Оруэлл"],
                            "first_publish_year": 1949,
                            "cover_i": 42,
                        }
                    ]
                }
            )
        if path == "/works/OL123W.json":
            return _json(
                {
                    "title": "1984",
                    "description": {"value": "Роман-антиутопия."},
                    "subjects": ["Dystopia", "Totalitarianism", "Science fiction"],
                    "subject_places": ["London"],
                    "subject_people": ["Winston Smith"],
                    "subject_times": ["1984"],
                    "covers": [42, 43, 0],
                    "first_publish_date": "1949",
                    "authors": [{"author": {"key": "/authors/OL1A"}}],
                }
            )
        if path == "/authors/OL1A.json":
            return _json({"name": "Джордж Оруэлл"})
        return _json({"error": "unexpected"}, status=404)
    if host in {"covers.openlibrary.org", "books.google.com"}:
        return _image()
    if host == "www.googleapis.com":
        if path == "/books/v1/volumes":
            return _json(
                {
                    "items": [
                        {
                            "id": "gb1",
                            "volumeInfo": {
                                "title": "1984",
                                "authors": ["George Orwell"],
                                "publishedDate": "1949-06-08",
                                "imageLinks": {
                                    "thumbnail": "http://books.google.com/books/content?id=gb1&img=1&zoom=1"
                                },
                            },
                        }
                    ]
                }
            )
        if path == "/books/v1/volumes/gb1":
            return _json(
                {
                    "id": "gb1",
                    "volumeInfo": {
                        "title": "1984",
                        "subtitle": "A Novel",
                        "authors": ["George Orwell"],
                        "description": "English description",
                        "publishedDate": "1949-06-08",
                        "publisher": "Secker & Warburg",
                        "pageCount": 328,
                        "language": "en",
                        "categories": ["Fiction", "Dystopian"],
                        "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780451524935"}],
                        "imageLinks": {
                            "smallThumbnail": "http://books.google.com/books/content?id=gb1&img=1&zoom=5&edge=curl",
                            "thumbnail": "http://books.google.com/books/content?id=gb1&img=1&zoom=1&edge=curl",
                            "small": "http://books.google.com/books/content?id=gb1&img=1&zoom=2",
                            "medium": "http://books.google.com/books/content?id=gb1&img=1&zoom=3",
                            "large": "http://books.google.com/books/content?id=gb1&img=1&zoom=4",
                            "extraLarge": "http://books.google.com/books/content?id=gb1&img=1&zoom=6",
                        },
                    },
                }
            )
        return _json({"error": "unexpected"}, status=404)
    return _json({"error": f"unexpected host {host}"}, status=500)


def mock_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))


def _settings(**updates: Any) -> Any:
    return get_settings().model_copy(
        update={"tmdb_api_key": "test-key", "omdb_api_key": "", "google_books_api_key": "", **updates}
    )


async def test_tmdb_provider_mapping() -> None:
    settings = _settings()
    async with mock_client() as client:
        provider = TmdbProvider(settings, client)
        candidates = await provider.search("Начало", template="movie", limit=5)
        assert [c.external_id for c in candidates] == ["movie:27205"]
        assert candidates[0].title == "Начало"
        assert candidates[0].year == 2010
        assert candidates[0].source_url == "https://www.themoviedb.org/movie/27205"
        tv_candidates = await provider.search("Во все тяжкие", template="series", limit=5)
        assert tv_candidates[0].source_url == "https://www.themoviedb.org/tv/1396"

        movie = await provider.fetch("movie:27205")
        assert movie.template == "movie"
        assert movie.title == "Начало"
        assert movie.year == 2010
        assert movie.description and "Кобб" in movie.description
        assert movie.meta["genres"] == ["Боевик", "Фантастика"]
        assert movie.meta["keywords"] == ["dreams", "heist"]
        assert movie.meta["runtime_minutes"] == 148
        assert movie.meta["countries"] == ["США", "Великобритания"]
        assert {e.provider for e in movie.external_ids} == {"tmdb", "imdb"}
        assert [t.title for t in movie.titles] == ["Inception"]
        by_type: dict[str, int] = {}
        for rel in movie.related:
            by_type[rel.relation_type] = by_type.get(rel.relation_type, 0) + 1
        assert by_type == {"directed_by": 1, "written_by": 1, "starring": 2}

        tv = await provider.fetch("tv:1396", template="series")
        assert tv.template == "series"
        assert tv.end_year == 2013
        assert tv.meta["seasons_count"] == 5
        assert tv.meta["network"] == "AMC"
        assert tv.meta["keywords"] == ["drug dealer", "cancer"]
        assert any(rel.relation_type == "written_by" and rel.title == "Винс Гиллиган" for rel in tv.related)

        season_candidates = await provider.search("Во все тяжкие 2", template="season", limit=5)
        assert [candidate.external_id for candidate in season_candidates] == [
            "season:1396:2",
            "season:1396:1",
        ]
        assert all(candidate.template == "season" for candidate in season_candidates)
        assert season_candidates[0].title == "Во все тяжкие — Сезон 2"
        assert season_candidates[0].year == 2009
        assert season_candidates[0].image_url and season_candidates[0].image_url.endswith("/season2.jpg")
        assert season_candidates[0].source_url == "https://www.themoviedb.org/tv/1396/season/2"
        assert season_candidates[0].raw["parent_tv_id"] == 1396
        assert season_candidates[0].raw["season_number"] == 2
        generic_seasons = await provider.search("Во все тяжкие", template="season", limit=5)
        assert [candidate.external_id for candidate in generic_seasons] == [
            "season:1396:1",
            "season:1396:2",
        ]
        assert await provider.list_tv_seasons("tv:1396") == [1, 2]

        _, season, episodes = await provider.fetch_tv_season("tv:1396", 1)
        assert season == 1
        assert [ep.external_id for ep in episodes] == ["episode:1396:1:1", "episode:1396:1:2"]
        assert episodes[0].meta["season_number"] == 1
        assert episodes[0].title == "Пилот"

        season_payload, bundle_episodes = await provider.fetch_tv_season_bundle("tv:1396", 1)
        assert [ep.external_id for ep in bundle_episodes] == [
            "episode:1396:1:1",
            "episode:1396:1:2",
        ]
        assert season_payload.template == "season"
        assert season_payload.external_id == "season:1396:1"
        assert season_payload.title == "Сезон 1"
        assert season_payload.description == "Первый сезон."
        assert season_payload.year == 2008
        assert season_payload.poster_url and season_payload.poster_url.endswith("/season1.jpg")
        assert season_payload.meta["season_number"] == 1
        assert season_payload.meta["episodes_count"] == 2
        assert season_payload.meta["air_date"] == "2008-01-20"
        assert any(
            item.provider == "tmdb" and item.external_id == "season:1396:1"
            for item in season_payload.external_ids
        )
        season_relations = {(rel.relation_type, rel.title) for rel in season_payload.related}
        assert ("written_by", "Винс Гиллиган") in season_relations
        assert ("starring", "Брайан Крэнстон") in season_relations

        fetched_season = await provider.fetch("season:1396:1", template="season")
        assert fetched_season.external_id == "season:1396:1"
        assert fetched_season.template == "season"
        assert provider._parse_id("season:1396:1", "season") == ("season", "1396:1")


async def test_apply_tmdb_creates_people_media_and_protects_manual(db_session: AsyncSession) -> None:
    settings = _settings()
    async with mock_client() as client:
        entity, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="tmdb",
            external_id="movie:27205",
            category="film",
            client=client,
        )
        assert report["action"] == "created"
        assert report["related_entities_created"] == 3
        assert report["relations_created"] == 4
        assert report["media_path"].startswith("posters/")

        detail = await get_entity_detail(db_session, entity.id)
        assert detail.title == "Начало"
        assert detail.template == "movie"
        assert detail.meta["genres"] == ["Боевик", "Фантастика"]
        assert detail.meta["keywords"] == ["dreams", "heist"]
        assert {e.provider for e in detail.external_ids} == {"tmdb", "imdb"}
        assert len(detail.media) == 1
        poster_path = settings.media_dir / detail.media[0].path
        assert poster_path.is_file()
        assert poster_path.read_bytes() == PNG_DATA
        assert detail.media[0].thumbnail_path
        assert (settings.media_dir / detail.media[0].thumbnail_path).is_file()
        relations = {(r.relation_type, r.entity.title) for r in detail.relations}
        assert ("directed_by", "Кристофер Нолан") in relations
        assert ("starring", "Леонардо ДиКаприо") in relations
        assert len(detail.relations) == 4
        starring = next(r for r in detail.relations if r.relation_type == "starring")
        assert starring.attributes.get("character") in {"Дом Кобб", "Артур"}
        # Обложки людей (profile_path TMDB) скачиваются локально вместе с превью.
        assert all(rel.entity.poster_remote_url for rel in detail.relations)
        assert all(rel.entity.poster_path for rel in detail.relations)
        person_detail = await get_entity_detail(
            db_session, next(r.entity.id for r in detail.relations if r.entity.title == "Кристофер Нолан")
        )
        assert len(person_detail.media) == 1
        assert (settings.media_dir / person_detail.media[0].path).read_bytes() == PNG_DATA
        # Кэш сырого ответа.
        assert await db_session.scalar(select(func.count(SourceRecord.id))) == 1

        # Ручное значение защищено при fill_empty.
        entity.description = "Моё описание"
        entity.meta["genres"] = ["Мой жанр"]
        entity.meta["keywords"] = ["ручное слово"]
        await db_session.commit()
        async with mock_client() as client2:
            _, report2 = await enrichment.apply_provider_item(
                db_session,
                settings,
                provider_name="tmdb",
                external_id="movie:27205",
                entity_id=entity.id,
                mode="fill_empty",
                client=client2,
            )
        assert report2["action"] == "updated"
        assert report2["related_entities_created"] == 0
        assert report2["relations_created"] == 0
        assert report2["relations_existing"] == 4
        refreshed = await get_entity_detail(db_session, entity.id)
        assert refreshed.description == "Моё описание"
        assert refreshed.meta["genres"] == ["Мой жанр"]
        assert refreshed.meta["keywords"] == ["ручное слово"]

        # overwrite заменяет описание и метаданные провайдера.
        async with mock_client() as client3:
            _, report3 = await enrichment.apply_provider_item(
                db_session,
                settings,
                provider_name="tmdb",
                external_id="movie:27205",
                entity_id=entity.id,
                mode="overwrite",
                client=client3,
            )
        assert "description" in report3["updated_fields"]
        overwritten = await get_entity_detail(db_session, entity.id)
        assert overwritten.description and "Кобб" in overwritten.description
        assert overwritten.meta["genres"] == ["Боевик", "Фантастика"]
        assert overwritten.meta["keywords"] == ["dreams", "heist"]
        assert len(overwritten.media) == 1


async def test_tmdb_collection_franchise_and_artist_releases(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    async with mock_client() as client:
        provider = TmdbProvider(settings, client)
        candidates = await provider.search("Моана", template="franchise", limit=5)
        assert [c.external_id for c in candidates] == ["collection:10"]
        assert candidates[0].title == "Моана. Коллекция"
        assert candidates[0].template == "franchise"
        assert candidates[0].image_url and candidates[0].image_url.endswith("/moana-collection.jpg")
        assert candidates[0].source_url == "https://www.themoviedb.org/collection/10"

        payload = await provider.fetch("collection:10", template="franchise")
        assert payload.template == "franchise"
        assert payload.description and "Моаны" in payload.description
        assert payload.image_url and payload.image_url.endswith("/moana-collection.jpg")
        assert [(r.title, r.template, r.relation_type) for r in payload.related] == [
            ("Моана", "movie", "contains"),
            ("Моана 2", "movie", "contains"),
        ]
        assert [r.meta.get("release_date") for r in payload.related] == ["2016-11-23", "2024-11-27"]
        assert [r.position for r in payload.related] == [1, 2]
        assert all(r.image_url for r in payload.related)

        # В коллекцию не попадает пустая заглушка «Моана 3» без даты.
        assert all("Моана 3" not in r.title for r in payload.related)
        franchise, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="tmdb",
            external_id="collection:10",
            template="franchise",
            client=client,
        )
        assert report["action"] == "created"
        assert report["related_entities_created"] == 2
        assert report["relations_created"] == 2
        assert await db_session.scalar(select(func.count(Entity.id)).where(Entity.title == "Моана 3")) == 0
        detail = await get_entity_detail(db_session, franchise.id)
        assert detail.template == "franchise"
        assert detail.description and "Моаны" in detail.description
        assert len(detail.media) == 1
        assert {e.external_id for e in detail.external_ids} == {"collection:10"}
        parts = sorted(
            [r for r in detail.relations if r.relation_type == "contains"],
            key=lambda r: r.position or 0,
        )
        assert [(r.entity.title, r.entity.template) for r in parts] == [
            ("Моана", "movie"),
            ("Моана 2", "movie"),
        ]
        assert all(r.entity.poster_path for r in parts)
        part_detail = await get_entity_detail(db_session, parts[0].entity.id)
        assert len(part_detail.media) == 1
        assert any(e.provider == "tmdb" and e.external_id == "movie:1" for e in part_detail.external_ids)

        # Повторный импорт коллекции не плодит франшизу и части.
        _again, report_again = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="tmdb",
            external_id="collection:10",
            template="franchise",
            client=client,
        )
        assert report_again["action"] == "updated"
        assert report_again["related_entities_created"] == 0
        assert report_again["relations_existing"] == 2

        # Музыка: исполнитель и поиск его альбомов по MBID.
        artist, artist_report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="musicbrainz",
            external_id="artist-1",
            template="artist",
            client=client,
        )
        assert artist_report["action"] == "created"
        assert artist_report["related_entities_created"] == 2
        assert artist_report["relations_created"] == 2
        assert artist_report["media_action"] == "stored"
        artist_detail = await get_entity_detail(db_session, artist.id)
        assert len(artist_detail.media) == 1
        assert artist_detail.media[0].provider == "deezer"
        assert artist_detail.poster_path == artist_detail.media[0].path
        assert artist_detail.poster_url and "daft.jpg" in artist_detail.poster_url
        members = {
            rel.entity.title: rel for rel in artist_detail.relations if rel.relation_type == "member_of"
        }
        assert set(members) == {"Thomas Bangalter", "Guy-Manuel de Homem-Christo"}
        assert members["Thomas Bangalter"].entity.template == "person"
        assert members["Thomas Bangalter"].direction == "out"
        assert members["Thomas Bangalter"].label == "состав"
        assert members["Thomas Bangalter"].attributes["roles"] == ["guitar"]
        assert members["Thomas Bangalter"].attributes["begin"] == "1993-01-01"
        found = await enrichment.search_artist_releases(db_session, settings, entity_id=artist.id, limit=10)
        assert found["artist_mbid"] == "artist-1"
        assert found["provider"] == "musicbrainz"
        assert found["artist_name"] == "Daft Punk"
        assert [c["external_id"] for c in found["candidates"]] == ["rel-1", "rel-2"]
        assert [c["template"] for c in found["candidates"]] == ["album", "album"]
        assert found["candidates"][0]["year"] == 2013


async def test_artist_releases_provider_selection(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    artist = await entity_service.create_entity(
        db_session,
        EntityCreate(
            category="artist",
            title="Daft Punk",
            external_ids=[ExternalIdInput(provider="deezer", external_id="artist:101")],
        ),
        check_duplicates=False,
    )
    found = await enrichment.search_artist_releases(
        db_session,
        settings,
        entity_id=artist.id,
        provider_name="deezer",
        limit=10,
    )
    assert found["provider"] == "deezer"
    assert found["artist_external_id"] == "artist:101"
    assert found["artist_mbid"] is None
    assert [candidate["title"] for candidate in found["candidates"]] == [
        "Random Access Memories",
        "Discovery",
    ]
    assert all(candidate["provider"] == "deezer" for candidate in found["candidates"])
    async with mock_client() as client:
        album, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="deezer",
            external_id="album:201",
            template="album",
            download_media=False,
            client=client,
        )
    assert report["action"] == "created"
    detail = await get_entity_detail(db_session, album.id)
    assert detail.title == "Random Access Memories"
    assert detail.year == 2013
    assert detail.meta["genres"] == ["Electronic"]
    assert detail.meta["track_count"] == 2
    relations_by_type: dict[str, list[Any]] = {}
    for relation in detail.relations:
        relations_by_type.setdefault(relation.relation_type, []).append(relation)
    assert relations_by_type["performed_by"][0].entity.title == "Daft Punk"
    assert [rel.entity.title for rel in relations_by_type["contains"]] == [
        "Give Life Back to Music",
        "The Game of Love",
    ]


async def test_apply_album_songs_artist_and_reuse(db_session: AsyncSession) -> None:
    settings = _settings()
    async with mock_client() as client:
        album, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="musicbrainz",
            external_id="rel-1",
            category="album",
            client=client,
        )
    assert report["action"] == "created"
    assert report["related_entities_created"] == 3
    assert report["relations_created"] == 3
    detail = await get_entity_detail(db_session, album.id)
    assert detail.title == "Random Access Memories"
    assert detail.year == 2013
    assert detail.meta["genres"] == ["electronic", "funk"]
    assert detail.meta["keywords"] == ["french house", "Grammy"]
    assert detail.meta["label"] == "Columbia"
    assert detail.meta["track_count"] == 2
    assert detail.meta["duration_minutes"] == 10
    assert len(detail.media) == 1
    assert detail.meta["album_type"] == "Album"
    by_type = {r.relation_type: r for r in detail.relations}
    assert by_type["performed_by"].entity.title == "Daft Punk"
    songs = sorted(
        [r for r in detail.relations if r.relation_type == "contains"], key=lambda r: r.position or 0
    )
    assert [s.entity.title for s in songs] == ["Give Life Back to Music", "The Game of Love"]
    assert songs[0].attributes == {"disc_number": 1, "track_number": 1, "duration_seconds": 265}
    assert songs[1].attributes["track_number"] == 2
    song_detail = await get_entity_detail(db_session, songs[0].entity.id)
    assert song_detail.meta["duration_seconds"] == 265
    assert song_detail.relations[0].direction == "in"
    assert song_detail.relations[0].relation_type == "contains"
    # Обложка альбома скопирована песням треклиста.
    assert len(song_detail.media) == 1
    assert song_detail.poster_path == song_detail.media[0].path
    assert (settings.media_dir / song_detail.media[0].path).read_bytes() == PNG_DATA
    second_song = await get_entity_detail(db_session, songs[1].entity.id)
    assert len(second_song.media) == 1
    assert second_song.poster_path == second_song.media[0].path

    # Если у песни пропала обложка, обогащение песни берёт обложку альбома.
    for asset in list(song_detail.media):
        (settings.media_dir / asset.path).unlink(missing_ok=True)
    await db_session.execute(delete(MediaAsset).where(MediaAsset.entity_id == songs[0].entity.id))
    await db_session.execute(
        Entity.__table__.update().where(Entity.id == songs[0].entity.id).values(poster_url=None)
    )
    await db_session.commit()
    async with mock_client() as client_song:
        _, song_report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="musicbrainz",
            external_id="rec-1",
            entity_id=songs[0].entity.id,
            template="song",
            client=client_song,
        )
    assert song_report["media_action"] == "stored"
    repaired_song = await get_entity_detail(db_session, songs[0].entity.id)
    assert len(repaired_song.media) == 1
    assert repaired_song.poster_path == repaired_song.media[0].path
    assert (settings.media_dir / repaired_song.media[0].path).read_bytes() == PNG_DATA

    # Второй альбом: артист и трек rec-1 переиспользуются, новый только трек rec-9.
    async with mock_client() as client2:
        _, report2 = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="musicbrainz",
            external_id="rel-2",
            category="album",
            client=client2,
        )
    assert report2["action"] == "created"
    assert report2["related_entities_created"] == 1
    assert report2["relations_created"] == 3
    # Артист и песня rec-1 не задублированы: 2 альбома + 3 песни + 1 артист.
    # SourceRecord: два альбома и ручное обогащение песни rec-1.
    assert await db_session.scalar(select(func.count(SourceRecord.id))) == 3


async def test_apply_book_and_enrich_with_google_books(db_session: AsyncSession) -> None:
    settings = _settings()
    async with mock_client() as client:
        book, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="openlibrary",
            external_id="OL123W",
            category="book",
            client=client,
        )
    assert report["action"] == "created"
    assert report["related_entities_created"] == 1
    assert report["media_path"]
    detail = await get_entity_detail(db_session, book.id)
    assert detail.title == "1984"
    assert detail.year == 1949
    assert detail.meta["genres"][:3] == ["Dystopia", "Totalitarianism", "Science fiction"]
    assert detail.meta["keywords"] == ["London", "Winston Smith", "1984"]
    relations = {(r.relation_type, r.entity.title) for r in detail.relations}
    assert relations == {("authored_by", "Джордж Оруэлл")}

    # Заполняем пустые поля из Google Books, не перезаписывая описание Open Library.
    async with mock_client() as client2:
        _, report2 = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="googlebooks",
            external_id="gb1",
            entity_id=book.id,
            mode="fill_empty",
            download_media=False,
            client=client2,
        )
    assert report2["action"] == "updated"
    enriched = await get_entity_detail(db_session, book.id)
    assert enriched.description and "антиутопия" in enriched.description
    assert enriched.meta["pages"] == 328
    assert enriched.meta["isbn"] == "9780451524935"
    assert enriched.meta["publisher"] == "Secker & Warburg"
    assert "googlebooks" in {e.provider for e in enriched.external_ids}
    assert enriched.meta["genres"][:3] == ["Dystopia", "Totalitarianism", "Science fiction"]


async def test_openlibrary_and_googlebooks_providers_mapping() -> None:
    settings = _settings()
    async with mock_client() as client:
        ol = OpenLibraryProvider(settings, client)
        ol_candidates = await ol.search("1984", template="book")
        assert ol_candidates[0].source_url == "https://openlibrary.org/works/OL123W"
        book = await ol.fetch("OL123W")
        assert book.title == "1984"
        assert book.year == 1949
        assert book.meta["genres"][0] == "Dystopia"
        assert book.meta["keywords"] == ["London", "Winston Smith", "1984"]
        assert book.related[0].title == "Джордж Оруэлл"
        assert book.related[0].relation_type == "authored_by"

        gb = GoogleBooksProvider(settings, client)
        gb_candidates = await gb.search("1984", template="book")
        assert gb_candidates[0].source_url == "https://books.google.com/books?id=gb1"
        gb_book = await gb.fetch("gb1")
        assert gb_book.title == "1984"
        assert gb_book.year == 1949
        assert gb_book.meta["pages"] == 328
        assert gb_book.meta["isbn"] == "9780451524935"
        assert gb_book.image_url and gb_book.image_url.startswith("https://")
        assert gb_book.titles[0].title == "A Novel"


async def test_musicbrainz_provider_mapping() -> None:
    settings = _settings()
    async with mock_client() as client:
        mb = MusicBrainzProvider(settings, client)
        artist_candidates = await mb.search("Daft Punk", template="artist")
        assert artist_candidates[0].source_url == "https://musicbrainz.org/artist/artist-1"
        album_candidates = await mb.search("Daft Punk", template="album")
        assert album_candidates[0].source_url.startswith("https://musicbrainz.org/release/rel-")
        song_candidates = await mb.search("Daft Punk", template="song")
        assert song_candidates[0].source_url == "https://musicbrainz.org/recording/rec-1"
        album = await mb.fetch("rel-1", template="album")
        assert album.template == "album"
        assert album.title == "Random Access Memories"
        assert album.meta["genres"] == ["electronic", "funk"]
        assert album.meta["keywords"] == ["french house", "Grammy"]
        assert album.meta["track_count"] == 2
        assert album.image_url and album.image_url.endswith("/rel-1/front-500")
        assert {r.template for r in album.related} == {"artist", "song"}

        artist = await mb.fetch("artist-1", template="artist")
        assert artist.template == "artist"
        assert artist.title == "Daft Punk"
        assert artist.meta["genres"] == ["electronic"]
        assert artist.meta["keywords"] == ["french house"]
        members = [r for r in artist.related if r.relation_type == "member_of"]
        assert {m.title for m in members} == {"Thomas Bangalter", "Guy-Manuel de Homem-Christo"}
        assert all(m.template == "person" for m in members)
        thomas = next(m for m in members if m.title == "Thomas Bangalter")
        assert thomas.attributes["roles"] == ["guitar"]
        assert thomas.attributes["begin"] == "1993-01-01"
        assert thomas.external_ids[0].external_id == "person-1"
        assert [m.position for m in members] == [1, 2]
        with pytest.raises(ProviderError):
            await mb.fetch("rel-1")


async def test_itunes_album_and_song_provider_mapping() -> None:
    settings = _settings()
    async with mock_client() as client:
        itunes = ItunesProvider(settings, client)
        album_candidates = await itunes.search("Daft Punk", template="album", limit=5)
        assert [c.external_id for c in album_candidates] == ["album:201"]
        assert album_candidates[0].title == "Random Access Memories"
        assert album_candidates[0].subtitle == "Daft Punk"
        assert album_candidates[0].template == "album"
        song_candidates = await itunes.search("Daft Punk", template="song", limit=5)
        assert [c.external_id for c in song_candidates] == ["song:301"]
        assert song_candidates[0].template == "song"
        assert song_candidates[0].year == 2013
        releases = await itunes.search_artist_releases("artist:555", limit=10)
        assert [c.external_id for c in releases] == ["album:201"]
        assert releases[0].title == "Три пути"
        album = await itunes.fetch("album:201", template="album")
        assert album.title == "Random Access Memories"
        assert album.year == 2013
        assert album.meta["genres"] == ["Electronic"]
        assert album.meta["release_date"] == "2013-05-17"
        assert album.meta["track_count"] == 2
        assert album.meta["duration_minutes"] == 10
        assert album.image_url and "600x600bb" in album.image_url
        assert {(rel.template, rel.relation_type) for rel in album.related} == {
            ("artist", "performed_by"),
            ("song", "contains"),
        }
        tracks = [rel for rel in album.related if rel.template == "song"]
        assert [track.title for track in tracks] == [
            "Give Life Back to Music",
            "The Game of Love",
        ]
        assert tracks[0].attributes["duration_seconds"] == 265
        assert tracks[0].external_ids[0].external_id == "song:301"
        song = await itunes.fetch("song:301", template="song")
        assert song.title == "Give Life Back to Music"
        assert song.year == 2013
        assert song.meta["duration_seconds"] == 265
        assert song.meta["preview_url"] == "https://example.invalid/itunes-preview.m4a"
        assert song.related[0].title == "Daft Punk"
        assert song.related[0].relation_type == "performed_by"


async def test_deezer_provider_album_song_and_releases() -> None:
    settings = _settings()
    async with mock_client() as client:
        deezer = DeezerProvider(settings, client)
        artists = await deezer.search("Daft Punk", template="artist", limit=5)
        assert "artist:101" in [c.external_id for c in artists]
        albums = await deezer.search("Daft Punk", template="album", limit=5)
        assert [c.external_id for c in albums] == ["album:201"]
        assert albums[0].title == "Random Access Memories"
        songs = await deezer.search("Daft Punk", template="song", limit=5)
        assert [c.external_id for c in songs] == ["track:301"]
        assert songs[0].template == "song"
        releases = await deezer.search_artist_releases("artist:101", limit=10)
        assert [c.external_id for c in releases] == ["album:202", "album:201"]
        artist = await deezer.fetch("artist:101", template="artist")
        assert artist.title == "Daft Punk"
        assert artist.meta["albums_count"] == 9
        assert artist.meta["fans_count"] == 500000
        assert artist.image_url == "https://cdn-images.deezer.com/artist/daft.jpg"
        album = await deezer.fetch("album:201", template="album")
        assert album.title == "Random Access Memories"
        assert album.year == 2013
        assert album.meta["genres"] == ["Electronic"]
        assert album.meta["label"] == "Columbia"
        assert album.meta["track_count"] == 2
        assert album.meta["duration_minutes"] == 10
        assert album.related[0].title == "Daft Punk"
        tracks = [rel for rel in album.related if rel.template == "song"]
        assert [track.title for track in tracks] == [
            "Give Life Back to Music",
            "The Game of Love",
        ]
        assert tracks[0].attributes == {
            "disc_number": 1,
            "track_number": 1,
            "duration_seconds": 265,
        }
        assert tracks[0].meta["preview_url"] == "https://example.invalid/deezer-preview.mp3"
        song = await deezer.fetch("track:301", template="song")
        assert song.title == "Give Life Back to Music"
        assert song.year == 2013
        assert song.meta["duration_seconds"] == 265
        assert song.related[0].title == "Daft Punk"
        assert song.related[0].relation_type == "performed_by"


async def test_discogs_provider_artist_members_and_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DiscogsProvider, "min_interval", 0)
    settings = _settings(discogs_token="test-token")
    async with mock_client() as client:
        discogs = DiscogsProvider(settings, client)
        assert discogs.is_configured()
        artists = await discogs.search("Daft Punk", template="artist", limit=5)
        assert [c.external_id for c in artists] == ["artist:100"]
        assert artists[0].source_url == "https://www.discogs.com/artist/100-Daft-Punk"
        albums = await discogs.search("Daft Punk", template="album", limit=5)
        assert [c.external_id for c in albums] == ["release:500"]
        assert albums[0].year == 2013
        releases = await discogs.search_artist_releases("artist:100", limit=10)
        assert [c.external_id for c in releases] == ["release:500", "release:502"]
        assert [c.title for c in releases] == ["Random Access Memories", "Discovery"]
        artist = await discogs.fetch("artist:100", template="artist")
        assert artist.title == "Daft Punk"
        assert artist.description == "Французский электронный дуэт."
        assert artist.image_url == "https://i.discogs.com/artist.jpg"
        members = [rel for rel in artist.related if rel.relation_type == "member_of"]
        assert [member.title for member in members] == [
            "Thomas Bangalter",
            "Guy-Manuel de Homem-Christo",
        ]
        assert members[0].attributes == {"role": "участник"}
        assert members[1].attributes == {"role": "бывший участник"}
        assert members[0].external_ids[0].external_id == "artist:1001"
        album = await discogs.fetch("release:500", template="album")
        assert album.title == "Random Access Memories"
        assert album.year == 2013
        assert album.meta["genres"] == ["Electronic", "House"]
        assert album.meta["label"] == "Columbia"
        assert album.meta["track_count"] == 2
        assert album.meta["duration_minutes"] == 10
        assert album.image_url == "https://i.discogs.com/ram.jpg"
        tracks = [rel for rel in album.related if rel.relation_type == "contains"]
        assert [track.title for track in tracks] == [
            "Give Life Back to Music",
            "The Game of Love",
        ]
        assert tracks[0].attributes["duration_seconds"] == 265
        assert tracks[1].attributes["duration_seconds"] == 322
        artist_relations = [rel for rel in album.related if rel.relation_type == "performed_by"]
        assert artist_relations[0].title == "Daft Punk"
        assert artist_relations[0].external_ids[0].external_id == "artist:100"


async def test_discogs_artist_members_search_and_load(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DiscogsProvider, "min_interval", 0)
    settings = _settings(discogs_token="test-token")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    artist = await entity_service.create_entity(
        db_session,
        EntityCreate(
            category="artist",
            title="Daft Punk",
            external_ids=[ExternalIdInput(provider="discogs", external_id="artist:100")],
        ),
        check_duplicates=False,
    )
    found = await enrichment.search_artist_members(
        db_session, settings, entity_id=artist.id, provider_name="discogs"
    )
    assert found["provider"] == "discogs"
    assert found["artist_external_id"] == "artist:100"
    assert [candidate["external_id"] for candidate in found["candidates"]] == [
        "artist:1001",
        "artist:1002",
    ]
    assert found["candidates"][0]["roles"] == ["участник"]
    assert found["candidates"][1]["roles"] == ["бывший участник"]
    report = await enrichment.load_artist_members(
        db_session,
        settings,
        entity_id=artist.id,
        provider_name="discogs",
        selected_items=[{"provider": "discogs", "external_id": "artist:1001"}],
    )
    assert report["created"] == 1
    assert report["relations_created"] == 1
    detail = await get_entity_detail(db_session, artist.id)
    members = {rel.entity.title: rel for rel in detail.relations if rel.relation_type == "member_of"}
    assert set(members) == {"Thomas Bangalter"}
    assert members["Thomas Bangalter"].attributes == {"role": "участник"}
    person_detail = await get_entity_detail(db_session, members["Thomas Bangalter"].entity.id)
    assert any(
        ext.provider == "discogs" and ext.external_id == "artist:1001" for ext in person_detail.external_ids
    )


async def test_itunes_clip_provider_and_apply(db_session: AsyncSession) -> None:
    settings = _settings()
    async with mock_client() as client:
        itunes = ItunesProvider(settings, client)
        assert await itunes.search("Не сейчас", template="movie") == []
        candidates = await itunes.search("Не сейчас", template="clip", limit=5)
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.provider == "itunes"
        assert candidate.external_id == "clip:1516825825"
        assert candidate.title == "Не сейчас!"
        assert candidate.subtitle == "Lumen"
        assert candidate.year == 2020
        assert candidate.template == "clip"
        assert candidate.image_url and "600x600bb" in candidate.image_url
        assert candidate.source_url == "https://music.apple.com/ru/video/1516825825"

        payload = await itunes.fetch("clip:1516825825")
        assert payload.template == "clip"
        assert payload.title == "Не сейчас!"
        assert payload.year == 2020
        assert payload.description and "Концертный клип" in payload.description
        assert payload.meta["release_date"] == "2020-06-08"
        assert payload.meta["duration_seconds"] == 218
        assert payload.meta["genres"] == ["Rock"]
        assert payload.meta["preview_url"] == "https://example.invalid/preview.mp4"
        assert payload.image_url and "600x600bb" in payload.image_url
        assert len(payload.related) == 1
        related = payload.related[0]
        assert related.title == "Lumen"
        assert related.template == "artist"
        assert related.relation_type == "performed_by"
        assert related.external_ids[0].provider == "itunes"
        assert related.external_ids[0].external_id == "artist:555"
        with pytest.raises(ProviderError):
            await itunes.fetch("clip:not-a-number")

        clip, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="itunes",
            external_id="clip:1516825825",
            category="clip",
            client=client,
        )
        assert report["action"] == "created"
        assert report["related_entities_created"] == 1
        assert report["relations_created"] == 1
        assert report["media_action"] == "stored"
        detail = await get_entity_detail(db_session, clip.id)
        assert detail.template == "clip"
        assert detail.category.slug == "clip"
        assert detail.meta["duration_seconds"] == 218
        assert len(detail.media) == 1
        assert detail.poster_path == detail.media[0].path
        relation = next(rel for rel in detail.relations if rel.relation_type == "performed_by")
        assert relation.entity.title == "Lumen"
        assert relation.entity.template == "artist"
        artist_detail = await get_entity_detail(db_session, relation.entity.id)
        # Исполнитель клипа без обложки получил портрет из Deezer.
        assert len(artist_detail.media) == 1
        assert artist_detail.media[0].provider == "deezer"
        assert artist_detail.poster_path == artist_detail.media[0].path


async def test_itunes_artist_provider_search_and_apply(db_session: AsyncSession) -> None:
    settings = _settings()
    async with mock_client() as client:
        itunes = ItunesProvider(settings, client)
        candidates = await itunes.search("Lumen", template="artist", limit=5)
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.provider == "itunes"
        assert candidate.external_id == "artist:555"
        assert candidate.title == "Lumen"
        assert candidate.subtitle == "Rock"
        assert candidate.template == "artist"
        assert candidate.source_url == "https://music.apple.com/ru/artist/lumen/555"
        assert candidate.image_url and "600x600bb" in candidate.image_url

        payload = await itunes.fetch("artist:555", template="artist")
        assert payload.template == "artist"
        assert payload.title == "Lumen"
        assert payload.meta["genres"] == ["Rock"]
        assert [(item.provider, item.external_id) for item in payload.external_ids] == [
            ("itunes", "artist:555")
        ]
        assert payload.external_ids[0].url == "https://music.apple.com/ru/artist/lumen/555"

        artist, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="itunes",
            external_id="artist:555",
            category="artist",
            client=client,
        )
        assert report["action"] == "created"
        detail = await get_entity_detail(db_session, artist.id)
        assert detail.title == "Lumen"
        assert detail.template == "artist"
        assert detail.meta["genres"] == ["Rock"]
        assert {(item.provider, item.external_id) for item in detail.external_ids} == {
            ("itunes", "artist:555")
        }
        # Обложка исполнителя подтягивается фолбэком Deezer.
        assert detail.poster_path is not None


async def test_provider_retry_after_backoff_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()

    def make_client(handler: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(provider_base, "_sleep", fake_sleep)
    monkeypatch.setattr(provider_base, "backoff_delay", lambda attempt: float(attempt))

    # Retry-After числом: пауза ровно по заголовку, затем успех.
    calls = {"count": 0}

    def handler_429_then_ok(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, headers={"retry-after": "2.5"})
        return _json({"ok": True})

    async with make_client(handler_429_then_ok) as client:
        provider = Provider(settings, client)
        provider.name = "dummy"
        assert await provider._get_json("https://example.test/data") == {"ok": True}
    assert calls["count"] == 2
    assert sleeps == [2.5]

    # 5xx повторяется с экспоненциальным backoff (подменён на номер попытки).
    sleeps.clear()
    calls["count"] = 0

    def handler_503(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < 3:
            return httpx.Response(503)
        return _json({"ok": True})

    async with make_client(handler_503) as client:
        provider = Provider(settings, client)
        provider.name = "dummy"
        assert await provider._get_json("https://example.test/data") == {"ok": True}
    assert sleeps == [1.0, 2.0]

    # Исчерпаны все 5 попыток: Retry-After ограничен 30 секундами, сообщение понятное.
    sleeps.clear()
    attempts = {"count": 0}

    def handler_always_429(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(429, headers={"retry-after": "100"})

    async with make_client(handler_always_429) as client:
        provider = Provider(settings, client)
        provider.name = "googlebooks"
        with pytest.raises(ProviderError) as excinfo:
            await provider._get_json("https://example.test/data")
    assert attempts["count"] == 5
    assert sleeps == [30.0, 30.0, 30.0, 30.0]
    message = str(excinfo.value)
    assert "googlebooks" in message
    assert "HTTP 429" in message
    assert "превышен лимит запросов" in message
    assert "попытка 5 из 5" in message

    # Таймауты.
    sleeps.clear()

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with make_client(handler_timeout) as client:
        provider = Provider(settings, client)
        provider.name = "tmdb"
        with pytest.raises(ProviderError) as timeout_exc:
            await provider._get_json("https://example.test/data", retries=3)
    assert sleeps == [1.0, 2.0]
    assert "превышено время ожидания" in str(timeout_exc.value)
    assert "таймаут, попытка 3 из 3" in str(timeout_exc.value)

    # Сетевые ошибки.
    sleeps.clear()

    def handler_network(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    async with make_client(handler_network) as client:
        provider = Provider(settings, client)
        provider.name = "openlibrary"
        with pytest.raises(ProviderError) as network_exc:
            await provider._get_json("https://example.test/data", retries=2)
    assert sleeps == [1.0]
    assert "сетевая ошибка" in str(network_exc.value)
    assert "no route" in str(network_exc.value)
    assert "попытка 2 из 2" in str(network_exc.value)

    # 404 и 400 не повторяются.
    sleeps.clear()

    def handler_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with make_client(handler_404) as client:
        provider = Provider(settings, client)
        provider.name = "tmdb"
        with pytest.raises(ProviderError, match="запись не найдена"):
            await provider._get_json("https://example.test/data")
    assert sleeps == []

    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad request")

    async with make_client(handler_400) as client:
        provider = Provider(settings, client)
        provider.name = "tmdb"
        with pytest.raises(ProviderError, match="HTTP 400"):
            await provider._get_json("https://example.test/data")
    assert sleeps == []

    # Разбор Retry-After: число, HTTP-дата, ограничения.
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("999") == provider_base.MAX_RETRY_AFTER
    assert parse_retry_after("-5") == 0.0
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert parse_retry_after("Thu, 01 Jan 2026 12:00:10 GMT", now=now) == 10.0
    assert parse_retry_after("Thu, 01 Jan 2026 11:59:00 GMT", now=now) == 0.0


async def test_provider_network_error_reports_cause_with_empty_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    cause = ConnectionResetError(104, "Connection reset by peer")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("") from cause

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = Provider(settings, client)
        provider.name = "tmdb"
        with pytest.raises(ProviderError) as excinfo:
            await provider._get_json("https://example.test/data", retries=1)
    message = str(excinfo.value)
    assert "tmdb: сетевая ошибка" in message
    assert "ConnectError" in message
    assert "ConnectionResetError" in message
    assert "Connection reset by peer" in message
    assert "попытка 1 из 1" in message


async def test_provider_search_api_and_apply_endpoint(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())

    providers = (await client.get("/api/v1/providers")).json()
    tmdb_info = next(p for p in providers if p["code"] == "tmdb")
    assert tmdb_info["configured"] is True

    search = await client.post(
        "/api/v1/providers/search",
        json={"query": "Начало", "category": "film", "provider": "tmdb", "limit": 5},
    )
    assert search.status_code == 200, search.text
    data = search.json()
    assert data["errors"] == []
    assert [c["external_id"] for c in data["candidates"]] == ["movie:27205"]
    assert data["candidates"][0]["source_url"] == "https://www.themoviedb.org/movie/27205"

    applied = await client.post(
        "/api/v1/providers/apply",
        json={"provider": "tmdb", "external_id": "movie:27205", "category": "film"},
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["entity"]["title"] == "Начало"
    assert body["report"]["action"] == "created"
    film_id = body["entity"]["id"]

    # Сериал + загрузка эпизодов только по запросу.
    series_resp = await client.post(
        "/api/v1/providers/apply",
        json={"provider": "tmdb", "external_id": "tv:1396", "category": "series"},
    )
    assert series_resp.status_code == 200, series_resp.text
    series_id = series_resp.json()["entity"]["id"]
    series_detail = (await client.get(f"/api/v1/entities/{series_id}")).json()
    assert series_detail["meta"]["seasons_count"] == 5
    # Эпизоды автоматически не загружаются (есть только связи с людьми).
    assert not any(rel["relation_type"] == "contains" for rel in series_detail["relations"])

    episodes_resp = await client.post(
        "/api/v1/providers/load-episodes", json={"entity_id": series_id, "season_numbers": [1]}
    )
    assert episodes_resp.status_code == 200, episodes_resp.text
    assert episodes_resp.json()["created"] == 2
    assert episodes_resp.json()["seasons_created"] == 1
    series_after = (await client.get(f"/api/v1/entities/{series_id}")).json()
    season_edges = sorted(
        [r for r in series_after["relations"] if r["relation_type"] == "contains"],
        key=lambda r: r["position"],
    )
    assert [r["entity"]["title"] for r in season_edges] == ["Сезон 1"]
    assert season_edges[0]["entity"]["template"] == "season"
    assert season_edges[0]["attributes"] == {"season_number": 1}
    season_id = season_edges[0]["entity"]["id"]
    season_detail = (await client.get(f"/api/v1/entities/{season_id}")).json()
    assert season_detail["template"] == "season"
    assert season_detail["description"] == "Первый сезон."
    assert season_detail["meta"]["season_number"] == 1
    assert season_detail["meta"]["episodes_count"] == 2
    assert any(
        item["provider"] == "tmdb" and item["external_id"] == "season:1396:1"
        for item in season_detail["external_ids"]
    )
    season_relations = {(r["relation_type"], r["entity"]["title"]) for r in season_detail["relations"]}
    assert ("written_by", "Винс Гиллиган") in season_relations
    assert ("starring", "Брайан Крэнстон") in season_relations
    contained = sorted(
        [
            r
            for r in season_detail["relations"]
            if r["relation_type"] == "contains" and r["direction"] == "out"
        ],
        key=lambda r: r["position"],
    )
    assert [r["entity"]["title"] for r in contained] == ["Пилот", "Кот в мешке"]
    assert contained[0]["attributes"] == {"season_number": 1, "episode_number": 1}
    episode_card = (await client.get(f"/api/v1/entities/{contained[0]['entity']['id']}")).json()
    assert episode_card["template"] == "episode"
    assert episode_card["meta"]["season_number"] == 1

    # Повторная загрузка эпизодов идемпотентна, в том числе из карточки сезона.
    repeat = await client.post(
        "/api/v1/providers/load-episodes", json={"entity_id": series_id, "season_numbers": [1]}
    )
    assert repeat.json()["created"] == 0
    assert repeat.json()["existing"] == 2
    assert repeat.json()["seasons_created"] == 0
    season_repeat = await client.post("/api/v1/providers/load-episodes", json={"entity_id": season_id})
    assert season_repeat.status_code == 200, season_repeat.text
    assert season_repeat.json()["created"] == 0
    assert season_repeat.json()["existing"] == 2
    assert season_repeat.json()["seasons"] == [1]

    # Асинхронная загрузка эпизодов ставит задание load_episodes для worker-а.
    async_resp = await client.post(
        "/api/v1/providers/load-episodes/async",
        json={"entity_id": series_id, "season_numbers": [1]},
    )
    assert async_resp.status_code == 202, async_resp.text
    async_job = async_resp.json()
    assert async_job["type"] == "load_episodes" and async_job["status"] == "queued"
    async with get_sessionmaker()() as worker_session:
        claimed = await claim_next_job(worker_session)
        assert claimed is not None and claimed.id == async_job["id"]
        finished_episodes = await execute_job(worker_session, settings, async_job["id"])
    assert finished_episodes.status == "succeeded", finished_episodes.error
    assert finished_episodes.result and finished_episodes.result["existing"] == 2

    # Фоновая задача обогащения: ставим в очередь и обрабатываем как worker.
    job_resp = await client.post(
        "/api/v1/providers/enrich",
        json={"items": [{"entity_id": film_id, "provider": "tmdb", "external_id": "movie:27205"}]},
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = job_resp.json()["id"]
    assert job_resp.json()["status"] == "queued"
    async with get_sessionmaker()() as worker_session:
        claimed = await claim_next_job(worker_session)
        assert claimed is not None and claimed.id == job_id
        finished = await execute_job(worker_session, settings, job_id)
    assert finished.status == "succeeded", finished.error
    assert finished.result and finished.result["succeeded"] == 1
    job_check = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert job_check["status"] == "succeeded"


async def test_import_batch_dry_run_commit_idempotent_and_resolve(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())

    items = [
        {"provider": "tmdb", "external_id": "movie:27205", "category": "film"},
        {"provider": "tmdb", "external_id": "tv:1396", "category": "series"},
    ]
    dry = await client.post("/api/v1/import/batch", json={"items": items, "dry_run": True})
    assert dry.status_code == 200, dry.text
    dry_report = dry.json()
    assert dry_report["dry_run"] is True
    assert [i["action"] for i in dry_report["items"]] == ["create", "create"]
    assert dry_report["items"][0]["title"] == "Начало"
    assert dry_report["items"][0]["related_by_template"]["person"] == 4
    assert (await client.get("/api/v1/search", params={"q": "Начало"})).json()["total"] == 0

    commit = await client.post(
        "/api/v1/import/batch",
        json={"items": [*items, {"provider": "tmdb", "external_id": "movie:999", "category": "film"}]},
    )
    assert commit.status_code == 200, commit.text
    report = commit.json()
    assert report["created"] == 2
    assert report["failed"] == 1
    assert "404" in report["errors"][0]["error"]
    assert (await client.get("/api/v1/search", params={"q": "Начало"})).json()["total"] == 1

    # Повторный импорт обновляет, а не плодит дубли.
    again = await client.post("/api/v1/import/batch", json={"items": items})
    assert again.status_code == 200
    assert again.json()["created"] == 0
    assert again.json()["updated"] == 2
    assert (await client.get("/api/v1/search", params={"q": "Начало"})).json()["total"] == 1

    resolve = await client.post(
        "/api/v1/import/resolve",
        json={
            "provider": "tmdb",
            "items": [{"title": "Начало", "year": 2010, "category": "film"}],
        },
    )
    assert resolve.status_code == 200, resolve.text
    resolved = resolve.json()["items"][0]
    assert resolved["suggested"]["external_id"] == "movie:27205"
    assert resolved["suggested"]["match_confidence"] >= 0.9
    assert resolved["candidates"][0]["provider"] == "tmdb"

    nothing = await client.post(
        "/api/v1/import/resolve",
        json={"provider": "tmdb", "items": [{"title": "Ничего", "category": "film"}]},
    )
    assert nothing.json()["items"][0]["suggested"] is None


async def test_music_cover_fallback_providers_and_import(db_session: AsyncSession) -> None:
    settings = _settings()
    async with mock_client() as client:
        deezer = DeezerCoverProvider(settings, client)
        assert (
            await deezer.find_music_cover("Lumen", "Тихий альбом", 2020)
            == "https://cdn-images.deezer.com/cover/tihiy.jpg"
        )
        # Исполнитель не совпадает — чужая обложка не берётся.
        assert await deezer.find_music_cover("Чужой", "Тихий альбом") is None
        itunes = ItunesProvider(settings, client)
        itunes_url = await itunes.find_music_cover("Lumen", "C4", 2004)
        assert itunes_url == "https://is1-ssl.mzstatic.com/image/600x600bb.jpg"

    await entity_service.create_entity(
        db_session,
        EntityCreate(
            category="artist",
            title="Lumen",
            external_ids=[ExternalIdInput(provider="musicbrainz", external_id="artist-lumen")],
        ),
    )
    async with mock_client() as client:
        album, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="musicbrainz",
            external_id="missing-caa",
            category="album",
            client=client,
        )
    assert report["action"] == "created"
    # Основная обложка CAA вернула 404, сработал фолбэк Deezer.
    assert report["media_action"] == "stored"
    assert report["media_provider"] == "deezer"
    album_detail = await get_entity_detail(db_session, album.id)
    assert album_detail.poster_url == "https://cdn-images.deezer.com/cover/tihiy.jpg"
    assert len(album_detail.media) == 1
    assert album_detail.media[0].provider == "deezer"
    assert album_detail.media[0].source_url == "https://cdn-images.deezer.com/cover/tihiy.jpg"
    songs = [rel for rel in album_detail.relations if rel.relation_type == "contains"]
    assert len(songs) == 1
    song_detail = await get_entity_detail(db_session, songs[0].entity.id)
    assert song_detail.poster_url == "https://cdn-images.deezer.com/cover/tihiy.jpg"
    assert len(song_detail.media) == 1
    assert song_detail.media[0].provider == "deezer"
    assert (settings.media_dir / song_detail.media[0].path).read_bytes() == PNG_DATA

    # Песня без альбомной обложки: фолбэк по исполнителю из метаданных.
    standalone_song = await entity_service.create_entity(
        db_session,
        EntityCreate(
            category="song",
            title="Тихий альбом",
            meta={"artists": ["Lumen"]},
        ),
    )
    async with mock_client() as client:
        cover_result = await enrichment.ensure_music_cover(
            db_session, settings, entity_id=standalone_song.id, client=client
        )
    assert cover_result["media_action"] == "stored"
    assert cover_result["media_provider"] == "deezer"
    standalone_detail = await get_entity_detail(db_session, standalone_song.id)
    assert len(standalone_detail.media) == 1
    assert standalone_detail.media[0].provider == "deezer"
