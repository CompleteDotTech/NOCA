# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""NOCA agent. Importing this package performs no initialization."""


def __getattr__(name: str):
    # Runtime type hints in store refer to the executor without loading it on import.
    if name == "executor":
        from importlib import import_module

        return import_module(".executor", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
