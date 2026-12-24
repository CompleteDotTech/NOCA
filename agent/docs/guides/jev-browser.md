<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Browser element selection

Enable `browser = true` under `[jev]` to make `jev_choose_element` available in browser steps. Obtain a browser `state` observation from the current session, then supply its ID, a target description, and up to 20 candidates with indices copied from its indexed elements and short descriptions. For example, a target of `open settings` could use candidates `[{"index": 3, "description": "Settings link"}, {"index": 8, "description": "Help link"}]`. Get a fresh state after navigation, switching tabs, reading page content, or interacting with the page.

Jev receives the target, the candidate indices and descriptions, and the choice instructions. Keep descriptions and the target free of credentials, field values, private page content and other sensitive information. The tool requires each candidate index to appear exactly once in the retained state's indexed DOM syntax, including new elements, shadow hosts and interactive scroll containers. The controller closes indexed nodes with ` />`, as in `[3]<a title=Settings />`. Page text can imitate that syntax because the controller serializes text without escaping it.

The result cites `source_observation` and has status `selected`, `none`, `ambiguous` or `unknown`. A selected result includes the candidate `index`. Matching descriptions shared by several candidates produce `ambiguous`. Low confidence or unavailable inference produces `unknown`. The selection is advisory. Check the intended element against a fresh browser state before acting, and use the normal browser tool and approval flow for the action.
