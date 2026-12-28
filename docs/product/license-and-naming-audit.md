# License and naming audit

**Release approval pending.** [ADR 0005](../decisions/0005-apache2-license-and-dependency-policy.md) permits MIT and Apache-2.0 for required core libraries and tracks independent tools and container images separately. The project license is [Apache-2.0](../../LICENSE).

The core inventory includes declarations outside the allowlist. Examples include HTTPX, Uvicorn, and Jinja2 under BSD-3-Clause and runtime npm dependencies under ISC or BSD. Some distributions offer multiple licenses or bundle separately licensed code. A permissive license or an Apache-compatible redistribution path does not itself satisfy the ADR. Review each exception, then replace the dependency or record an approved policy change. Preserve required license texts, notices, and source obligations with the shipped artifact.

## Name and trademark clearance

Working names are **AgentOpsFlow** (display) and **agentopsflow** (distribution and Compose). Clearance is pending.

- [ ] Search exact, spaced, hyphenated, and phonetically similar names across GitHub, PyPI, npm, Docker Hub, domains, and relevant product directories. Record dates, queries, and potentially confusing uses.
- [ ] Search relevant national and regional trademark registers and WIPO for similar marks in software and cloud services. Review target markets, goods and services, and relevant unregistered use with the release owner.
- [ ] Confirm namespace availability and ownership before publishing. Check names, logos, and copy for implied affiliation with Jenkins and other upstreams.
- [ ] Record the clearance decision and approved mark usage. Apache-2.0 section 6 governs use of project and upstream marks separately from code licensing.

## Container and independent tooling inventory

| Declared base reference | Role | Upstream licensing and scope |
| --- | --- | --- |
| `python:3.12-slim` | Backend and demo | CPython PSF license terms, Debian packages with individual terms |
| `python:3.12-slim-trixie` | Python runtime copied into the untrusted agent | CPython PSF license terms, copied runtime and bundled components require notice review |
| `node:22-alpine` | Console build | Node.js MIT with bundled notices, Alpine packages under individual terms |
| `nginx:1.27-alpine` | Console runtime | NGINX BSD-2-Clause, Alpine packages under individual terms |
| `jenkins/jenkins:lts-jdk21` | Controller | Jenkins MIT, OpenJDK GPL-2.0 with Classpath Exception, OS and plugins under individual terms |
| `jenkins/inbound-agent:jdk21` | Both Jenkins agents | Jenkins Remoting MIT, OpenJDK GPL-2.0 with Classpath Exception, OS packages under individual terms |

Dockerfiles add Git (GPL-2.0), curl (curl license), util-linux (mixed licenses), and runtime libraries. The controller resolves plugins and their transitive dependencies from [plugins.txt](../../infrastructure/jenkins/controller/plugins.txt). The untrusted agent installs explicitly versioned Pytest, HTTPX, FastAPI, Pydantic, and Uvicorn plus their resolver-selected dependencies. GitHub Actions uses checkout, setup-python and setup-node as separately deployed build tools.

Image references are mutable tags. Verify platform-specific digests and export an SBOM for each built image and build stage, including copied binaries, distro packages, wheels, plugin archives, and their notices. Capture resolved plugin versions and applicable source-offer requirements before redistributing images. The Docker daemon was inaccessible during this audit, so image component inventories and redistribution obligations remain unverified.

## Python metadata snapshot

The table covers the dependency closures of the backend manifest, CI tools, and demo requirements under the available local Windows Python 3.14 environment. Versions and license declarations come from installed distribution metadata. These are observations rather than release pins. Linux Python 3.12 containers can resolve different versions, wheel bundles, and marker-selected packages. Record and review that resolution for every release target, including the agent pins and native binaries. Validate actual license files when metadata is ambiguous.

| Distribution | Local version | Declared license | Dependency closure |
| --- | --- | --- | --- |
| alembic | 1.20.1 | MIT | Backend runtime |
| annotated-doc | 0.0.4 | MIT | Backend runtime, Demo |
| annotated-types | 0.7.0 | MIT License | Backend runtime, Demo |
| anyio | 4.12.1 | MIT | Backend runtime, Demo |
| certifi | 2026.10.23 | MPL-2.0 | Backend runtime, Demo |
| cffi | 2.1.0 | MIT-0 | Backend runtime |
| click | 8.4.1 | BSD-3-Clause | Backend runtime, Demo |
| colorama | 0.4.6 | BSD-3-Clause | Backend runtime, Backend build and CI, Demo |
| cryptography | 49.0.0 | Apache-2.0 OR BSD-3-Clause | Backend runtime |
| fastapi | 0.167.0 | MIT | Backend runtime, Demo |
| greenlet | 3.3.2 | MIT AND PSF-2.0 | Backend runtime |
| h11 | 0.16.0 | MIT | Backend runtime, Demo |
| httpcore | 1.0.9 | BSD-3-Clause | Backend runtime, Demo |
| httpx | 0.28.1 | BSD-3-Clause | Backend runtime, Demo |
| idna | 3.18 | BSD-3-Clause | Backend runtime, Demo |
| iniconfig | 2.3.0 | MIT | Backend build and CI, Demo |
| Jinja2 | 3.1.6 | BSD License | Backend runtime |
| Mako | 1.4.3 | MIT | Backend runtime |
| MarkupSafe | 3.0.3 | BSD-3-Clause | Backend runtime |
| opentelemetry-api | 1.46.1 | Apache-2.0 | Backend runtime, Demo |
| packaging | 26.0 | Apache-2.0 OR BSD-2-Clause | Backend build and CI, Demo |
| pluggy | 1.6.0 | MIT | Backend build and CI, Demo |
| pycparser | 3.0 | BSD-3-Clause | Backend runtime |
| pydantic | 2.13.4 | MIT | Backend runtime, Demo |
| pydantic-settings | 2.14.2 | MIT | Backend runtime |
| pydantic_core | 2.46.4 | MIT | Backend runtime, Demo |
| Pygments | 2.20.0 | BSD-2-Clause | Backend build and CI, Demo |
| PyJWT | 2.13.0 | MIT | Backend runtime |
| PyMySQL | 1.2.4 | MIT | Backend runtime (`v1.6-A` `MYSQL_VIEW` read-only connector; ADR-0005 verified) |
| pytest | 9.0.3 | MIT | Backend build and CI, Demo |
| python-dotenv | 1.2.1 | BSD-3-Clause | Backend runtime |
| python-multipart | 0.0.32 | Apache-2.0 | Backend runtime |
| ruff | 0.15.1 | MIT License | Backend build and CI |
| setuptools | 83.0.0 | MIT | Backend build and CI |
| SQLAlchemy | 2.0.51 | MIT | Backend runtime |
| starlette | 1.10.0 | BSD-3-Clause | Backend runtime, Demo |
| typing-inspection | 0.4.2 | MIT | Backend runtime, Demo |
| typing_extensions | 4.16.0 | PSF-2.0 | Backend runtime, Demo |
| uvicorn | 0.40.0 | BSD-3-Clause | Backend runtime, Demo |

## npm lockfile inventory

All 237 non-root lockfile entries are listed, including platform-specific optional packages. Scope follows the lockfile dev flag. The license column records lockfile declarations. Resolve each unresolved declaration against the corresponding tarball and inspect bundled notices before release. [Lockfile](../../frontend/package-lock.json)

| Package path | Version | License | Scope |
| --- | --- | --- | --- |
| `@asamuzakjp/css-color` | 3.2.0 | MIT | Dev |
| `@babel/helper-string-parser` | 7.29.17 | MIT | Runtime |
| `@babel/helper-validator-identifier` | 7.29.17 | MIT | Runtime |
| `@babel/parser` | 7.29.18 | MIT | Runtime |
| `@babel/types` | 7.29.18 | MIT | Runtime |
| `@csstools/color-helpers` | 5.1.0 | MIT-0 | Dev |
| `@csstools/css-calc` | 2.1.4 | MIT | Dev |
| `@csstools/css-color-parser` | 3.1.0 | MIT | Dev |
| `@csstools/css-parser-algorithms` | 3.0.5 | MIT | Dev |
| `@csstools/css-tokenizer` | 3.0.4 | MIT | Dev |
| `@ctrl/tinycolor` | 4.3.2 | MIT | Runtime |
| `@element-plus/icons-vue` | 2.3.2 | MIT | Runtime |
| `@esbuild/aix-ppc64` | 0.25.12 | MIT | Dev |
| `@esbuild/android-arm` | 0.25.12 | MIT | Dev |
| `@esbuild/android-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/android-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/darwin-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/darwin-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/freebsd-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/freebsd-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-arm` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-ia32` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-loong64` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-mips64el` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-ppc64` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-riscv64` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-s390x` | 0.25.12 | MIT | Dev |
| `@esbuild/linux-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/netbsd-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/netbsd-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/openbsd-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/openbsd-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/openharmony-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/sunos-x64` | 0.25.12 | MIT | Dev |
| `@esbuild/win32-arm64` | 0.25.12 | MIT | Dev |
| `@esbuild/win32-ia32` | 0.25.12 | MIT | Dev |
| `@esbuild/win32-x64` | 0.25.12 | MIT | Dev |
| `@floating-ui/core` | 1.8.0 | MIT | Runtime |
| `@floating-ui/dom` | 1.8.0 | MIT | Runtime |
| `@floating-ui/utils` | 0.2.12 | MIT | Runtime |
| `@intlify/core-base` | 11.4.29 | MIT | Runtime |
| `@intlify/devtools-types` | 11.4.29 | MIT | Runtime |
| `@intlify/message-compiler` | 11.4.29 | MIT | Runtime |
| `@intlify/shared` | 11.4.29 | MIT | Runtime |
| `@jridgewell/sourcemap-codec` | 1.6.0 | MIT | Runtime |
| `@one-ini/wasm` | 0.2.1 | MIT | Dev |
| `@popperjs/core` | 2.11.8 | MIT | Runtime |
| `@rollup/rollup-android-arm-eabi` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-android-arm64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-android-x64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-darwin-arm64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-darwin-x64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-freebsd-arm64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-freebsd-x64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-arm-gnueabihf` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-arm-musleabihf` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-arm64-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-arm64-musl` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-loong64-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-loong64-musl` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-ppc64-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-ppc64-musl` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-riscv64-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-riscv64-musl` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-s390x-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-x64-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-linux-x64-musl` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-openbsd-x64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-openharmony-arm64` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-win32-arm64-msvc` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-win32-ia32-msvc` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-win32-x64-gnu` | 4.70.2 | MIT | Dev |
| `@rollup/rollup-win32-x64-msvc` | 4.70.2 | MIT | Dev |
| `@types/chai` | 5.2.3 | MIT | Dev |
| `@types/deep-eql` | 4.0.2 | MIT | Dev |
| `@types/estree` | 1.0.11 | MIT | Dev |
| `@types/lodash` | 4.17.28 | MIT | Runtime |
| `@types/lodash-es` | 4.17.12 | MIT | Runtime |
| `@types/node` | 22.20.8 | MIT | Dev |
| `@types/web-bluetooth` | 0.0.21 | MIT | Runtime |
| `@vitejs/plugin-vue` | 5.2.4 | MIT | Dev |
| `@vitest/expect` | 3.2.7 | MIT | Dev |
| `@vitest/mocker` | 3.2.7 | MIT | Dev |
| `@vitest/mocker/node_modules/estree-walker` | 3.0.3 | MIT | Dev |
| `@vitest/pretty-format` | 3.2.7 | MIT | Dev |
| `@vitest/runner` | 3.2.7 | MIT | Dev |
| `@vitest/snapshot` | 3.2.7 | MIT | Dev |
| `@vitest/spy` | 3.2.7 | MIT | Dev |
| `@vitest/utils` | 3.2.7 | MIT | Dev |
| `@volar/language-core` | 2.4.15 | MIT | Dev |
| `@volar/source-map` | 2.4.15 | MIT | Dev |
| `@volar/typescript` | 2.4.15 | MIT | Dev |
| `@vue/compiler-core` | 3.5.47 | MIT | Runtime |
| `@vue/compiler-dom` | 3.5.47 | MIT | Runtime |
| `@vue/compiler-sfc` | 3.5.47 | MIT | Runtime |
| `@vue/compiler-ssr` | 3.5.47 | MIT | Runtime |
| `@vue/compiler-vue2` | 2.7.16 | MIT | Dev |
| `@vue/devtools-api` | 7.7.10 | MIT | Runtime |
| `@vue/devtools-kit` | 7.7.10 | MIT | Runtime |
| `@vue/devtools-shared` | 7.7.10 | MIT | Runtime |
| `@vue/language-core` | 2.2.12 | MIT | Dev |
| `@vue/language-core/node_modules/balanced-match` | 1.0.2 | MIT | Dev |
| `@vue/language-core/node_modules/brace-expansion` | 2.1.8 | MIT | Dev |
| `@vue/language-core/node_modules/minimatch` | 9.0.9 | ISC | Dev |
| `@vue/reactivity` | 3.5.47 | MIT | Runtime |
| `@vue/runtime-core` | 3.5.47 | MIT | Runtime |
| `@vue/runtime-dom` | 3.5.47 | MIT | Runtime |
| `@vue/server-renderer` | 3.5.47 | MIT | Runtime |
| `@vue/shared` | 3.5.47 | MIT | Runtime |
| `@vue/test-utils` | 2.6.0 | MIT | Dev |
| `@vueuse/core` | 15.0.0 | MIT | Runtime |
| `@vueuse/metadata` | 15.0.0 | MIT | Runtime |
| `@vueuse/shared` | 15.0.0 | MIT | Runtime |
| `abbrev` | 5.0.0 | ISC | Dev |
| `agent-base` | 7.1.4 | MIT | Dev |
| `alien-signals` | 1.0.13 | MIT | Dev |
| `assertion-error` | 2.0.1 | MIT | Dev |
| `async-validator` | 4.2.5 | MIT | Runtime |
| `balanced-match` | 4.0.4 | MIT | Dev |
| `birpc` | 2.9.0 | MIT | Runtime |
| `brace-expansion` | 5.1.4 | MIT | Dev |
| `cac` | 6.7.14 | MIT | Dev |
| `chai` | 5.3.3 | MIT | Dev |
| `check-error` | 2.1.3 | MIT | Dev |
| `commander` | 14.0.3 | MIT | Dev |
| `config-chain` | 1.1.13 | MIT | Dev |
| `copy-anything` | 4.1.5 | MIT | Runtime |
| `cssstyle` | 4.6.0 | MIT | Dev |
| `csstype` | 3.2.4 | MIT | Runtime |
| `data-urls` | 5.0.0 | MIT | Dev |
| `dayjs` | 1.11.23 | MIT | Runtime |
| `de-indent` | 1.0.2 | MIT | Dev |
| `debug` | 4.4.3 | MIT | Dev |
| `decimal.js` | 10.6.0 | MIT | Dev |
| `deep-eql` | 5.0.2 | MIT | Dev |
| `echarts` | 5.6.0 | Apache-2.0 | Runtime |
| `editorconfig` | 3.0.2 | MIT | Dev |
| `element-plus` | 2.14.9 | MIT | Runtime |
| `entities` | 7.0.1 | BSD-2-Clause | Runtime |
| `es-module-lexer` | 1.7.0 | MIT | Dev |
| `esbuild` | 0.25.12 | MIT | Dev |
| `estree-walker` | 2.0.2 | MIT | Runtime |
| `expect-type` | 1.4.0 | Apache-2.0 | Dev |
| `fdir` | 6.5.0 | MIT | Dev |
| `fsevents` | 2.3.3 | MIT | Dev |
| `glob` | 13.0.6 | BlueOak-1.0.0 | Dev |
| `he` | 1.2.0 | MIT | Dev |
| `hookable` | 5.5.3 | MIT | Runtime |
| `html-encoding-sniffer` | 4.0.0 | MIT | Dev |
| `http-proxy-agent` | 7.0.2 | MIT | Dev |
| `https-proxy-agent` | 7.0.6 | MIT | Dev |
| `iconv-lite` | 0.6.3 | MIT | Dev |
| `ini` | 1.3.8 | ISC | Dev |
| `is-potential-custom-element-name` | 1.0.1 | MIT | Dev |
| `js-beautify` | 2.0.3 | MIT | Dev |
| `js-cookie` | 3.0.8 | MIT | Dev |
| `js-tokens` | 9.0.1 | MIT | Dev |
| `jsdom` | 26.1.0 | MIT | Dev |
| `lodash` | 4.18.1 | MIT | Runtime |
| `lodash-es` | 4.18.1 | MIT | Runtime |
| `lodash-unified` | 1.0.3 | MIT | Runtime |
| `loupe` | 3.2.1 | MIT | Dev |
| `lru-cache` | 10.4.3 | ISC | Dev |
| `magic-string` | 0.30.21 | MIT | Runtime |
| `memoize-one` | 6.0.0 | MIT | Runtime |
| `minimatch` | 10.2.6 | BlueOak-1.0.0 | Dev |
| `minipass` | 7.1.3 | BlueOak-1.0.0 | Dev |
| `mitt` | 3.0.1 | MIT | Runtime |
| `ms` | 2.1.3 | MIT | Dev |
| `muggle-string` | 0.4.1 | MIT | Dev |
| `nanoid` | 3.3.20 | MIT | Runtime |
| `nopt` | 10.0.1 | ISC | Dev |
| `normalize-wheel-es` | 1.2.0 | BSD-3-Clause | Runtime |
| `nwsapi` | 2.2.28 | MIT | Dev |
| `parse5` | 7.3.0 | MIT | Dev |
| `parse5/node_modules/entities` | 6.0.1 | BSD-2-Clause | Dev |
| `path-browserify` | 1.0.1 | MIT | Dev |
| `path-scurry` | 2.0.2 | BlueOak-1.0.0 | Dev |
| `path-scurry/node_modules/lru-cache` | 11.6.0 | BlueOak-1.0.0 | Dev |
| `pathe` | 2.0.3 | MIT | Dev |
| `pathval` | 2.0.1 | MIT | Dev |
| `perfect-debounce` | 1.0.0 | MIT | Runtime |
| `picocolors` | 1.1.1 | ISC | Runtime |
| `picomatch` | 4.0.7 | MIT | Dev |
| `pinia` | 3.0.4 | MIT | Runtime |
| `postcss` | 8.5.34 | MIT | Runtime |
| `proto-list` | 1.2.4 | ISC | Dev |
| `punycode` | 2.3.1 | MIT | Dev |
| `rfdc` | 1.4.1 | MIT | Runtime |
| `rollup` | 4.70.2 | MIT | Dev |
| `rrweb-cssom` | 0.8.0 | MIT | Dev |
| `safer-buffer` | 2.1.2 | MIT | Dev |
| `saxes` | 6.0.0 | ISC | Dev |
| `semver` | 7.8.6 | ISC | Dev |
| `siginfo` | 2.0.0 | ISC | Dev |
| `source-map-js` | 1.3.0 | BSD-3-Clause | Runtime |
| `speakingurl` | 14.0.1 | BSD-3-Clause | Runtime |
| `stackback` | 0.0.2 | MIT | Dev |
| `std-env` | 3.10.0 | MIT | Dev |
| `strip-literal` | 3.1.0 | MIT | Dev |
| `superjson` | 2.2.7 | MIT | Runtime |
| `symbol-tree` | 3.2.4 | MIT | Dev |
| `tinybench` | 2.9.0 | MIT | Dev |
| `tinyexec` | 0.3.2 | MIT | Dev |
| `tinyglobby` | 0.2.17 | MIT | Dev |
| `tinypool` | 1.1.1 | MIT | Dev |
| `tinyrainbow` | 2.0.0 | MIT | Dev |
| `tinyspy` | 4.0.6 | MIT | Dev |
| `tldts` | 6.1.86 | MIT | Dev |
| `tldts-core` | 6.1.86 | MIT | Dev |
| `tough-cookie` | 5.1.2 | BSD-3-Clause | Dev |
| `tr46` | 5.1.1 | MIT | Dev |
| `tslib` | 2.3.0 | 0BSD | Runtime |
| `typescript` | 5.9.3 | Apache-2.0 | Runtime |
| `undici-types` | 6.21.0 | MIT | Dev |
| `vite` | 6.4.6 | MIT | Dev |
| `vite-node` | 3.2.4 | MIT | Dev |
| `vitest` | 3.2.7 | MIT | Dev |
| `vscode-uri` | 3.2.0 | MIT | Dev |
| `vue` | 3.5.47 | MIT | Runtime |
| `vue-component-type-helpers` | 3.4.1 | MIT | Runtime |
| `vue-i18n` | 11.4.29 | MIT | Runtime |
| `vue-i18n/node_modules/@vue/devtools-api` | 6.6.4 | MIT | Runtime |
| `vue-router` | 4.6.5 | MIT | Runtime |
| `vue-router/node_modules/@vue/devtools-api` | 6.6.4 | MIT | Runtime |
| `vue-tsc` | 2.2.12 | MIT | Dev |
| `w3c-xmlserializer` | 5.0.0 | MIT | Dev |
| `webidl-conversions` | 7.0.0 | BSD-2-Clause | Dev |
| `whatwg-encoding` | 3.1.1 | MIT | Dev |
| `whatwg-mimetype` | 4.0.0 | MIT | Dev |
| `whatwg-url` | 14.2.0 | MIT | Dev |
| `why-is-node-running` | 2.3.0 | MIT | Dev |
| `ws` | 8.23.2 | MIT | Dev |
| `xml-name-validator` | 5.0.0 | Apache-2.0 | Dev |
| `xmlchars` | 2.2.0 | MIT | Dev |
| `zrender` | 5.6.1 | BSD-3-Clause | Runtime |
