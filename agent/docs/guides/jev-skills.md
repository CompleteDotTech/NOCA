<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Jev skill selection

When `jev.skills` is enabled, the executor can use Jev to narrow the deferred execution skill catalog for a step. Assigned skills remain in the executor instructions. The selector receives the step instructions and an indexed list of candidate names and descriptions in one request. Candidates come from the step's profile and exclude assigned skills.

For example, a document editing step may retain a document skill and omit a skill clearly unrelated to the task. Relevance is advisory and may be mistaken. A small or oversized catalog, an oversized request, a failed or uncertain answer, or an empty selection leaves the full candidate catalog available. This feature does not change tool access or approval requirements.

Selection runs only for a new step with room in the budget for a prediction after the selection. A resumed step uses the full catalog without another selection request, even if execution paused before its first prediction.
