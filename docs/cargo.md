---
title: Cargo builds and artifact installation
description: Build and install Cargo artifacts for mixed Rust/Python projects
order: 1
module: fastws.cargo
---

`fastws.cargo` drives Cargo builds and atomic artifact installation for mixed Rust/Python projects.

`fastws.cargo` is not re-exported from `fastws`, so import it explicitly:

```python
from fastws.cargo import build, develop, stage_binaries
```

## Building and installing artifacts

`develop` builds and atomically installs a project's extension and opted-in binaries (`local=True` installs the extension in-tree without touching `.venv`, for isolated git worktrees). `build` and `stage_binaries` compile Cargo artifacts and stage native binaries for wheels.

{{< doc develop >}}

{{< doc build >}}

{{< doc stage_binaries >}}

{{< doc cargo >}}

## Helpers

{{< doc settings >}}

{{< doc members >}}

{{< doc sources >}}

{{< doc replace >}}

{{< doc ConfigError >}}
