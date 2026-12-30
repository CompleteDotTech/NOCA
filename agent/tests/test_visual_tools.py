# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from PIL import Image
from pydantic import ValidationError
from pydantic_ai import ModelRetry, Tool

from noca_agent.executor import Observation
from noca_agent.visual_tools import visual_tools


class VisualToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'screen.png'
        Image.new('RGB', (200, 100), 'red').save(self.path)
        self.observation = Observation('obs-1', 'computer', 'call-1', {}, [str(self.path)])
        self.observations = [self.observation]
        self.zoom, = visual_tools(self.observations)

    async def test_zoom_is_local_and_maps_back_to_original(self):
        result = await self.zoom('obs-1', 20, 10, 40, 30, 80)
        image = Image.open(BytesIO(base64.b64decode(result['screenshot'])))
        self.assertEqual(image.size, (80, 60))
        self.assertEqual(result['source_observation'], 'obs-1')
        self.assertEqual(result['coordinate_mapping'], {'origin_x':20, 'origin_y':10,
            'original_pixels_per_crop_pixel_x':.5, 'original_pixels_per_crop_pixel_y':.5})

    async def test_normalized_zoom_uses_the_original_grid_and_actual_crop_size(self):
        for scale in (1, 1000):
            zoom, = visual_tools(self.observations, scale)
            # On a 200x100 image both requests round to (20,10)..(60,40).
            result = await zoom('obs-1', .101 * scale, .102 * scale, .2 * scale, .3 * scale, 80)
            self.assertEqual(Image.open(BytesIO(base64.b64decode(result['screenshot']))).size, (80, 60))
            self.assertEqual(result['coordinate_mapping'], {'origin_x': .1 * scale, 'origin_y': .1 * scale,
                'grid_units_per_crop_unit_x': .2, 'grid_units_per_crop_unit_y': .3})

    async def test_grid_bounds_apply_before_zoom_rounding(self):
        zoom, = visual_tools(self.observations, 1000)
        for bounds in ((0, 0, 1000.1, 1000), (0, 999, 10, 1.01), (-.1, 0, 10, 10), (10, 10, 0, 10)):
            with self.subTest(bounds=bounds), self.assertRaisesRegex(ModelRetry, '0-1000'):
                await zoom('obs-1', *bounds)
        small = await zoom('obs-1', 999, 999, 1, 1, 20)
        self.assertEqual(Image.open(BytesIO(base64.b64decode(small['screenshot']))).size, (20, 20))
        self.assertEqual(small['coordinate_mapping']['origin_x'], 995)
        self.assertEqual(small['coordinate_mapping']['origin_y'], 990)

    def test_only_grid_zoom_accepts_fractional_coordinates(self):
        grid = Tool(visual_tools(self.observations, 1)[0])
        pixels = Tool(self.zoom)
        args = dict(observation_id='obs-1', x=.25, y=0, width=.5, height=.5)
        self.assertEqual(grid.function_schema.validator.validate_python(args)['x'], .25)
        with self.assertRaises(ValidationError):
            pixels.function_schema.validator.validate_python(args)
        for tool, kind, units in ((grid, 'number', '0-1 grid'), (pixels, 'integer', 'ORIGINAL screenshot pixels')):
            self.assertEqual(tool.function_schema.json_schema['properties']['x']['type'], kind)
            self.assertIn(units, tool.description)

    async def test_zoom_bounds_missing_source_and_oversize(self):
        for args in [('missing',0,0,10,10,100), ('obs-1',190,0,20,10,100), ('obs-1',0,0,1,100,2048)]:
            with self.assertRaises(ModelRetry): await self.zoom(*args)

    async def test_nested_zoom_rejected(self):
        self.observation.tool = 'zoom_screenshot'
        with self.assertRaises(ModelRetry): await self.zoom('obs-1',0,0,10,10)

    async def test_batch_images_are_selected_by_index_and_default_to_latest(self):
        # An action batch can return several images; the last shows the latest state.
        later = Path(self.temp.name) / 'later.png'
        Image.new('RGB', (300, 150), 'blue').save(later)
        self.observation.artifacts.append(str(later))
        latest = await self.zoom('obs-1', 0, 0, 10, 10)
        first = await self.zoom('obs-1', 0, 0, 10, 10, artifact_index=0)
        self.assertEqual((latest['source_artifact_index'], latest['original_size']['width']), (1, 300))
        self.assertEqual((first['source_artifact_index'], first['original_size']['width']), (0, 200))
        with self.assertRaisesRegex(ModelRetry, 'between 0 and 1'):
            await self.zoom('obs-1', 0, 0, 10, 10, artifact_index=2)
