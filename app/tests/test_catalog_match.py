import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from heather import catalog_match


class CatalogMatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_model_gets_only_public_metadata_and_returns_a_slot(self):
        request = {"recording": {"artist": "Artist", "title": "Track", "duration": 225, "liked": True},
                   "options": [{"title": "Track from the album", "duration": 226, "id": "private-field"}],
                   "history": ["private-field"]}

        async def ask(prompt, **kwargs):
            self.assertEqual(json.loads(prompt), {
                "recording": {"artist": "Artist", "title": "Track", "duration": 225},
                "options": [{"title": "Track from the album", "duration": 226}],
            })
            self.assertEqual(list(Path(kwargs["cwd"]).iterdir()), [])
            return {"data": {"candidate": 0}}

        with patch.object(catalog_match.claude, "oneshot", side_effect=ask) as oneshot:
            self.assertEqual(await catalog_match.choose(request), 0)
            oneshot.assert_awaited_once()

    async def test_invalid_input_or_model_output_cannot_select_a_recording(self):
        request = {"recording": {"artist": "Artist", "title": "Track", "duration": 225},
                   "options": [{"title": "Track from the album", "duration": 226}]}
        with patch.object(catalog_match.claude, "oneshot", new_callable=AsyncMock) as oneshot:
            with self.assertRaises(ValueError):
                await catalog_match.choose({**request, "options": request["options"] * 5})
            oneshot.assert_not_awaited()
            for data in ({"candidate": 1}, {"candidate": False}, {"candidate": 0, "artist": "Other"}, None):
                oneshot.return_value = {"data": data}
                self.assertIsNone(await catalog_match.choose(request))
