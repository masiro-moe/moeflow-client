# Frontend build — third-party dependencies

`src/moeflow_client/static/web/` is a compiled build of the MoeFlow frontend (`frontend-v2`, MIT, Copyright (c) 2022 kozzzx). The bundle embeds the following **direct** npm dependencies (resolved versions at build time); transitive dependencies and the complete license texts are available from the corresponding packages and the frontend lockfile in the private monorepo `masiro-moe/moeflow`.

| Package | Resolved version | License |
| --- | --- | --- |
| `@ant-design/icons` | 6.3.4 | MIT |
| `@emotion/core` | 10.3.1 | MIT |
| `@fortawesome/fontawesome-svg-core` | 1.3.0 | MIT |
| `@fortawesome/free-brands-svg-icons` | 5.15.4 | (CC-BY-4.0 AND MIT) |
| `@fortawesome/free-regular-svg-icons` | 5.15.4 | (CC-BY-4.0 AND MIT) |
| `@fortawesome/free-solid-svg-icons` | 5.15.4 | (CC-BY-4.0 AND MIT) |
| `@fortawesome/react-fontawesome` | 0.1.19 | MIT |
| `@jokester/ts-commonutil` | 0.6.1 | MIT |
| `@reduxjs/toolkit` | 1.9.7 | MIT |
| `@xsai-ext/providers-cloud` | 0.4.0-beta.12 | MIT |
| `@xsai/generate-object` | 0.4.4 | MIT |
| `@zip.js/zip.js` | 2.28.0 | BSD-3-Clause |
| `ag-psd` | 34.2.8 | MIT |
| `antd` | 6.7.4 | MIT |
| `antd-img-crop` | 4.30.0 | MIT |
| `antd-mobile` | 2.3.4 | MIT |
| `axios` | 1.8.2 | MIT |
| `blueimp-load-image` | 5.16.0 | MIT |
| `bowser` | 2.15.1 | MIT |
| `classnames` | 2.5.1 | MIT |
| `copy-to-clipboard` | 3.3.3 | MIT |
| `dayjs` | 1.11.23 | MIT |
| `debug` | 4.4.3 | MIT |
| `filepond` | 4.32.16 | MIT |
| `immer` | 9.0.21 | MIT |
| `jwt-decode` | 4.0.0 | MIT |
| `lodash-es` | 4.18.1 | MIT |
| `pepjs` | 0.5.3 | MIT |
| `polished` | 4.3.1 | MIT |
| `qs` | 6.17.2 | BSD-3-Clause |
| `rc-upload` | 3.3.4 | MIT |
| `react` | 18.3.1 | MIT |
| `react-cookie` | 4.1.1 | MIT |
| `react-dom` | 18.3.1 | MIT |
| `react-filepond` | 7.1.3 | MIT |
| `react-intl` | 5.25.1 | BSD-3-Clause |
| `react-redux` | 7.2.9 | MIT |
| `react-resize-detector` | 4.2.3 | MIT |
| `react-router-dom` | 5.3.4 | MIT |
| `react-use` | 17.6.1 | Unlicense |
| `redux` | 4.2.1 | MIT |
| `redux-devtools-extension` | 2.13.9 | MIT |
| `redux-saga` | 1.6.0 | MIT |
| `store` | 2.0.12 | MIT |
| `use-debounce` | 10.1.1 | MIT |
| `uuid` | 7.0.3 | MIT |
| `xsai` | 0.4.4 | MIT |
| `zod` | 3.25.76 | MIT |
| `zod-to-json-schema` | 3.25.2 | ISC |

Notes:
- `@fortawesome/free-*` icon packages are **CC-BY-4.0 AND MIT**. Redistributing the bundle requires preserving the Font Awesome attribution (https://fontawesome.com/license/free).
- `react-use` is published under the Unlicense; `@zip.js/zip.js`, `qs` and `react-intl` are BSD-3-Clause; `zod-to-json-schema` is ISC; the rest are MIT.
- The bundled UI font `assets/Label-Number-*.ttf` is a subfont of **ABeeZee** (SIL Open Font License 1.1). See `ABeeZee-OFL.txt`.
- MoeFlow brand assets (logo, mascot, default avatars) are part of the frontend build; no separate third-party license is asserted here. Confirm asset provenance with the frontend source repository before redistribution.
