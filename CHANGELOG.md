<!-- do not remove -->

## 0.0.60

### Bug Fixes

- Migrate `_repo_news` to `op.pages()` for `ghapi 2.1.18` ([#92](https://github.com/AnswerDotAI/fastws/pull/92)), thanks to [@jph00](https://github.com/jph00)


## 0.0.59

### New Features

- Count signature edits separately in ws-status ([#91](https://github.com/AnswerDotAI/fastws/pull/91)), thanks to [@jph00](https://github.com/jph00)


## 0.0.58

### New Features

- Use workspace Cargo settings for updates and look up branch tips through GhApi ([#90](https://github.com/AnswerDotAI/fastws/pull/90)), thanks to [@jph00](https://github.com/jph00)


## 0.0.57

### Breaking Changes

- Compare checkouts with GitHub directly and simplify workspace membership ([#89](https://github.com/AnswerDotAI/fastws/pull/89)), thanks to [@jph00](https://github.com/jph00)


## 0.0.56

### New Features

- Install missing workspace tools during ws-sync --setup ([#88](https://github.com/AnswerDotAI/fastws/pull/88)), thanks to [@jph00](https://github.com/jph00)


## 0.0.55

### Bug Fixes

- Preserve checkout locations when adding repositories by path ([#87](https://github.com/AnswerDotAI/fastws/pull/87)), thanks to [@jph00](https://github.com/jph00)


## 0.0.54

### New Features

- Build WebAssembly once after generating its assets ([#86](https://github.com/AnswerDotAI/fastws/pull/86)), thanks to [@jph00](https://github.com/jph00)


## 0.0.53

### New Features

- Use the local Codefacts checkout for workspace indexing and detailed status ([#85](https://github.com/AnswerDotAI/fastws/pull/85)), thanks to [@jph00](https://github.com/jph00)


## 0.0.52

### New Features

- Add Workspace and improve setup, editable removal and mixed builds ([#84](https://github.com/AnswerDotAI/fastws/pull/84)), thanks to [@jph00](https://github.com/jph00)


## 0.0.51

### Bug Fixes

- Restore cargo develop support for system Python ([#83](https://github.com/AnswerDotAI/fastws/pull/83)), thanks to [@jph00](https://github.com/jph00)


## 0.0.50

### New Features

- Use one Project per workspace checkout ([#82](https://github.com/AnswerDotAI/fastws/pull/82)), thanks to [@jph00](https://github.com/jph00)


## 0.0.49

### New Features

- Add ws-index and share workspace discovery ([#81](https://github.com/AnswerDotAI/fastws/pull/81)), thanks to [@jph00](https://github.com/jph00)


## 0.0.48

### New Features

- Support checkout paths and extras in ws-add, fix release selection and speed up Cargo sync ([#80](https://github.com/AnswerDotAI/fastws/pull/80)), thanks to [@jph00](https://github.com/jph00)


## 0.0.47

### New Features

- Use nlines for detailed ws-status views (--summary, --dirs, --stat) with categorized edit count tables ([#79](https://github.com/AnswerDotAI/fastws/issues/79))


## 0.0.46

### New Features

- Pass editable requirements to uv pip install via stdin (-r -) to avoid reinstalling unchanged projects ([#77](https://github.com/AnswerDotAI/fastws/issues/77))


## 0.0.45

### New Features

- Replace generated workspace pyproject.toml/uv sync with additive editable installs, fastws.toml config, and clean venv setup ([#76](https://github.com/AnswerDotAI/fastws/issues/76))
- Use local-disk sccache wrapper at .cargo/sccache, remove R2 support, and build native and wasm targets concurrently ([#74](https://github.com/AnswerDotAI/fastws/issues/74))


## 0.0.44

- fix sccache


## 0.0.43

### New Features

- Add ws-status --summary/--dirs/--stat, cargo develop --local, tomlkit config sync, shell rustc-wrapper, and remove cargo-wait/`run_tests` ([#72](https://github.com/AnswerDotAI/fastws/issues/72))


## 0.0.42

### New Features

- Default `cargo develop` and `cargo test` profile to `release`, add `--zig`/`--manylinux` support to `cargo stage` and `build_backend`, and pass `CARGO_INCREMENTAL=0` on clean repos during `ws-sync`
- Exclude Vite+ toolchain packages from pnpm minimumReleaseAge ([#71](https://github.com/AnswerDotAI/fastws/issues/71))


## 0.0.41

### New Features

- Defer cargo develop for bin Rust projects with package.json until after JS builds ([#70](https://github.com/AnswerDotAI/fastws/issues/70))


## 0.0.40

### New Features

- Add toolchain and R2 sccache setup to ws-setup, gate metadata-only editable builds on config settings, and run weekly rustup updates ([#69](https://github.com/AnswerDotAI/fastws/issues/69))


## 0.0.39

### New Features

- Support bin-only maturin crates in cargo develop and `build_backend`, run cargo update weekly, and remove fastws-cargo-key ([#68](https://github.com/AnswerDotAI/fastws/issues/68))


## 0.0.38

### New Features

- Sync Vite+ toolchain versions into root package.json and pnpm-workspace.yaml overrides ([#67](https://github.com/AnswerDotAI/fastws/issues/67))


## 0.0.37

### New Features

- Switch JS workspaces to Vite+/pnpm, add wasm and nested JS package support, respect excludes on discovery, and disable pytest autoload ([#66](https://github.com/AnswerDotAI/fastws/issues/66))
- Add npm tarball builds to ws-build, run JS builds in dependency order, and discover registered external and declared nested JS packages ([#65](https://github.com/AnswerDotAI/fastws/issues/65))
- Build native Rust/Python and JS projects concurrently in ws-sync, add --build-workers option defaulting to CPU count ([#64](https://github.com/AnswerDotAI/fastws/issues/64))

### Bugs Squashed

- ws-sync: cargo update runs after uv sync, so a stale Cargo.lock is unrecoverable ([#16](https://github.com/AnswerDotAI/fastws/issues/16))


## 0.0.36

### New Features

- Run nextest from captured builds and configure Cargo's source root ([#61](https://github.com/AnswerDotAI/fastws/pull/61)), thanks to [@jph00](https://github.com/jph00)
- Add configurable Cargo executable, root/target dir settings, and optional `FASTWS_CARGO_LOG` output capture for all fastws Cargo calls ([#60](https://github.com/AnswerDotAI/fastws/issues/60))


## 0.0.35

### New Features

- Print only relevant npm install findings (audit, unreviewedScripts) as formatted JSON instead of the full raw output ([#59](https://github.com/AnswerDotAI/fastws/issues/59))
- nextest ([#58](https://github.com/AnswerDotAI/fastws/issues/58))


## 0.0.34

### New Features

- Fix Suite.read so captured stdout of passing tests under successes: is no longer parsed as failures; only match failures inside failures ([#57](https://github.com/AnswerDotAI/fastws/issues/57))
- Add fastws.integrate snapshots, generic cargo check with JSON diagnostics, per-binary test timeouts, and dev-profile setting ([#56](https://github.com/AnswerDotAI/fastws/issues/56))
- Add `cargo_setup` to regenerate Cargo patches and compile-lock wrapper without pulling or building ([#55](https://github.com/AnswerDotAI/fastws/issues/55))


## 0.0.33

### New Features

- Run native Rust tests directly with shared timeout, serialize cargo develop with store locks, and make timing locks fail instead of proceed ([#54](https://github.com/AnswerDotAI/fastws/issues/54))
- Keep cargo develop builds in content-addressed store with atomic installs; hold timing lock per rustc call via ws-sync wrapper ([#53](https://github.com/AnswerDotAI/fastws/issues/53))


## 0.0.32

### New Features

- Add post-develop-module setting to run a generator module after installing extension and binaries in cargo develop ([#51](https://github.com/AnswerDotAI/fastws/issues/51))


## 0.0.31

### New Features

- Make `timing_lock` a no-op on Windows and import fcntl only on Unix, so Windows Cargo builds skip the timing lock ([#50](https://github.com/AnswerDotAI/fastws/issues/50))


## 0.0.30

### New Features

- Pass maturin feature flags and macOS linker flags to staged binary builds ([#49](https://github.com/AnswerDotAI/fastws/issues/49))


## 0.0.28

### New Features

- Add ws-news command to summarize recent GitHub releases or default-branch commits across workspace repos with LLM, with --since-last checkpoints ([#48](https://github.com/AnswerDotAI/fastws/issues/48))


## 0.0.27

### New Features

- Add cargo `run_tests` with parsed results and diagnostics, prefix build messages by package, expand ~ in paths, show stderr on CLI errors ([#47](https://github.com/AnswerDotAI/fastws/issues/47))


## 0.0.26

### New Features

- Add cargo wait command and `timing_lock` that keeps builds and timings apart; exit cleanly on Cargo failures and missing config settings ([#46](https://github.com/AnswerDotAI/fastws/issues/46))


## 0.0.25

### New Features

- Make fastws build backend usable without native-binaries: skip binary staging and treat maturin data dir as optional unless enabled ([#45](https://github.com/AnswerDotAI/fastws/issues/45))


## 0.0.24

### New Features

- cargo develop installs wheel data files from tool.maturin.data into the venv; make maturin a runtime dependency ([#44](https://github.com/AnswerDotAI/fastws/issues/44))
- Make fastws.`build_backend` editable builds install only metadata and a source .pth, leaving Rust compilation to cargo develop ([#43](https://github.com/AnswerDotAI/fastws/issues/43))


## 0.0.23

### New Features

- Regenerate uv no-build-isolation-package for fastws backend projects, skip publish=false crates in Cargo patches, unify TOML array replacement ([#42](https://github.com/AnswerDotAI/fastws/issues/42))


## 0.0.22

### New Features

- Install native binaries from all workspace default members, not just the root and binding crates ([#41](https://github.com/AnswerDotAI/fastws/issues/41))


## 0.0.21

### Bugs Squashed

- Clear stale binaries from the wheel-data scripts dir before staging native binaries ([#40](https://github.com/AnswerDotAI/fastws/issues/40))


## 0.0.20

### New Features

- Add cargo develop and cargo stage commands, maturin build backend for wheels with Cargo binaries, and run cargo develop in ws-sync ([#39](https://github.com/AnswerDotAI/fastws/issues/39))


## 0.0.19

### New Features

- Exclude tracked project templates with {placeholder} names from the uv workspace so sync does not fail on unparsable names ([#38](https://github.com/AnswerDotAI/fastws/issues/38))


## 0.0.18

### New Features

- Add install guidance when sccache or npm is missing: warn and continue without caching, or fail with nvm-based Node setup steps ([#37](https://github.com/AnswerDotAI/fastws/issues/37))


## 0.0.17

### New Features

- ws-remove: accept multiple repos, validate all targets up front, prompt per checkout, and run a single uv sync for the batch ([#36](https://github.com/AnswerDotAI/fastws/issues/36))


## 0.0.16

### New Features

- Support optional-dependency extras in repos.txt entries, unioned across shared and local lists and synced into workspace dependencies ([#35](https://github.com/AnswerDotAI/fastws/issues/35))


## 0.0.15

### New Features

- Merge tracked package.json.shared into root package.json on sync, and quiet routine npm install and build output ([#34](https://github.com/AnswerDotAI/fastws/issues/34))
- Explain Rust toolchain setup before JavaScript builds ([#33](https://github.com/AnswerDotAI/fastws/pull/33)), thanks to [@jph00](https://github.com/jph00)
- Sync JavaScript packages alongside Python and Rust members ([#30](https://github.com/AnswerDotAI/fastws/pull/30)), thanks to [@ncoop57](https://github.com/ncoop57)


## 0.0.14

### New Features

- Bootstrap workspaces with ws-setup ([#32](https://github.com/AnswerDotAI/fastws/pull/32)), thanks to [@jph00](https://github.com/jph00)


## 0.0.13

### New Features

- Build a selected package and its workspace dependencies ([#31](https://github.com/AnswerDotAI/fastws/pull/31)), thanks to [@jph00](https://github.com/jph00)
- Cache Rust compilation across workspace projects ([#28](https://github.com/AnswerDotAI/fastws/pull/28)), thanks to [@jph00](https://github.com/jph00)
- Add --workers option to ws-add ([#27](https://github.com/AnswerDotAI/fastws/pull/27)), thanks to [@ncoop57](https://github.com/ncoop57)

### Bugs Squashed

- Ignore unused Cargo patches in build cache keys ([#29](https://github.com/AnswerDotAI/fastws/pull/29)), thanks to [@jph00](https://github.com/jph00)


## 0.0.12

### New Features

- Improve DevX for external users ([#10](https://github.com/AnswerDotAI/fastws/pull/10)), thanks to [@kafkasl](https://github.com/kafkasl)


## 0.0.11

### New Features

- fastws: auto-generate Cargo  entries in .cargo/config.toml and treat all root git checkouts as crates, not just uv members ([#26](https://github.com/AnswerDotAI/fastws/issues/26))


## 0.0.10

### New Features

- Make ws-pull/ws-sync async, skipping repos whose GitHub origin has not moved; switch to fastgit Git API ([#25](https://github.com/AnswerDotAI/fastws/issues/25))
- Filter out Updating ([#24](https://github.com/AnswerDotAI/fastws/issues/24))


## 0.0.9

### New Features

- Add ws-build: build sdists of all workspace projects into a dists dir, skipping unchanged projects and pruning old versions ([#23](https://github.com/AnswerDotAI/fastws/issues/23))
- detect project from cwd, add --nodeps to skip the dependency closure, and map dir names to packages ([#22](https://github.com/AnswerDotAI/fastws/issues/22))
- Move `dep_key`, member graph, and closure helpers to ghapi (>=2.0.6) and use `dep_key`/`local_dep_graph`/`dep_closure` in core and releases ([#21](https://github.com/AnswerDotAI/fastws/issues/21))
- ws-sync: write content-hashed .git/fastws-cargo-key per crate, covering Cargo.lock and locally patched git deps, for uv cache-keys ([#20](https://github.com/AnswerDotAI/fastws/issues/20))
- Run cargo update before uv sync in `ws_sync` so Rust deps refresh first ([#19](https://github.com/AnswerDotAI/fastws/issues/19))
- Add out-of-tree repo support, auto-managed workspace excludes, and uv.sources preservation to ws-sync ([#18](https://github.com/AnswerDotAI/fastws/issues/18))


## 0.0.8

### New Features

- Add ws-releases: report unreleased commits across the workspace, with configurable skip patterns and repo exclusions ([#17](https://github.com/AnswerDotAI/fastws/pull/17)), thanks to [@jph00](https://github.com/jph00)
- Add once-daily dependency floating to `ws_sync` (uv sync -U + cargo update), with --upgrade flag to force ([#15](https://github.com/AnswerDotAI/fastws/issues/15))
- ws-sync skips uv sync for member dirs lacking pyproject.toml; ws-add resolves local folder names via origin remote ([#12](https://github.com/AnswerDotAI/fastws/issues/12))
- Allow bare folder name in ws-remove; separate directory deletion confirmation from metadata removal ([#9](https://github.com/AnswerDotAI/fastws/issues/9))
- Add `ws-remove` command to delete a repo from the workspace; refactor CLI wrappers with `@delegates` ([#8](https://github.com/AnswerDotAI/fastws/issues/8))
- Add [dev] extra to workspace dependencies and filter spurious warnings ([#7](https://github.com/AnswerDotAI/fastws/pull/7)), thanks to [@RensDimmendaal](https://github.com/RensDimmendaal)
- add --workers flag to ws-sync ([#6](https://github.com/AnswerDotAI/fastws/pull/6)), thanks to [@RensDimmendaal](https://github.com/RensDimmendaal)

### Bugs Squashed

- Preserving existing tool.uv.sources entries during ws-sync ([#14](https://github.com/AnswerDotAI/fastws/pull/14)), thanks to [@kafkasl](https://github.com/kafkasl)


## 0.0.7

### New Features

- Refactor Pyright editable path setup to write pyrightconfig.json instead of .pth files ([#4](https://github.com/AnswerDotAI/fastws/issues/4))


## 0.0.6

### New Features

- Add root-aware clone/pull helpers, auto-pull in ws-sync, and docstrings to CLI entry points ([#2](https://github.com/AnswerDotAI/fastws/issues/2))


## 0.0.5

### New Features

- Add ws-sync and ws-add commands with workspace metadata sync and Pyright editable path support ([#1](https://github.com/AnswerDotAI/fastws/issues/1))


## 0.0.3

- change names

## 0.0.2

- init release
