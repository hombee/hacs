## [3.12.0](https://github.com/hombee/hacs/compare/v3.11.0...v3.12.0) (2027-01-02)

### Features

* **thread:** expose on-demand router diagnostics to Hombee MCP ([385d0ab](https://github.com/hombee/hacs/commit/385d0abd2ddf52c6260d2c9b4bfd6ff59e944ae5))

## [3.11.0](https://github.com/hombee/hacs/compare/v3.10.0...v3.11.0) (2027-01-02)

### Features

* **logs:** expose on-demand Home Assistant journals to Hombee MCP ([1e1909e](https://github.com/hombee/hacs/commit/1e1909ed2b4476f123af6db5a2e53dd45a356caf))

## [3.10.0](https://github.com/hombee/hacs/compare/v3.9.1...v3.10.0) (2027-01-02)

### Features

* **matter:** retry UniFi verification per device and expose sync sensors ([ec71732](https://github.com/hombee/hacs/commit/ec7173272b8a9740fb176591f20083a3a2d175d8))

## [3.9.1](https://github.com/hombee/hacs/compare/v3.9.0...v3.9.1) (2027-01-02)

### Bug Fixes

* **matter:** recover UniFi sharing and report commissioning failures ([94c2701](https://github.com/hombee/hacs/commit/94c27016ac509042f6959f7a9c22ba249ea6b16e))

## [3.9.0](https://github.com/hombee/hacs/compare/v3.8.0...v3.9.0) (2027-01-02)

### Features

* **matter:** share Home Assistant devices with UniFi Network automatically ([ec6065e](https://github.com/hombee/hacs/commit/ec6065ed4b262301cbae9a5be90c8e611caaa740))

## [3.8.0](https://github.com/hombee/hacs/compare/v3.7.0...v3.8.0) (2027-01-01)

### Features

* **tv:** expose exact Music Assistant player links to Hombee ([3d1baf0](https://github.com/hombee/hacs/commit/3d1baf094afbd120e846c9084f7d8615f924ff3f))

## [3.7.0](https://github.com/hombee/hacs/compare/v3.6.1...v3.7.0) (2026-12-30)

### Features

* report home alert observations to the gateway ([0523795](https://github.com/hombee/hacs/commit/05237956077d5342ab7b9ef265e2d423d269d505))

## [3.6.1](https://github.com/hombee/hacs/compare/v3.6.0...v3.6.1) (2026-12-29)

### Bug Fixes

* **air:** replan after heater takeover and refine room and humidity control ([819fd3c](https://github.com/hombee/hacs/commit/819fd3c1347da8895e73de62afd5e7681f2ef2f7))

## [3.6.0](https://github.com/hombee/hacs/compare/v3.5.0...v3.6.0) (2026-12-27)

### Features

* **widgets:** stream scoped home changes and serve authenticated snapshots ([181c883](https://github.com/hombee/hacs/commit/181c88399ba263aad433dfdea798b4d70843c59a))

## [3.5.0](https://github.com/hombee/hacs/compare/v3.4.0...v3.5.0) (2026-12-20)

### Features

* **air:** learn building inertia and weather response and measure room forecast accuracy ([907fd16](https://github.com/hombee/hacs/commit/907fd16ce87ba9f5b6ea2bc0a256c18e152971e7))

## [3.4.0](https://github.com/hombee/hacs/compare/v3.3.2...v3.4.0) (2026-12-20)

### Features

* **air:** learn thermal response, balance wet exhaust and support PC and UV alarm variants ([dae5994](https://github.com/hombee/hacs/commit/dae5994d8570be1e3ff770189196d9c237bcdb49))

## [3.3.2](https://github.com/hombee/hacs/compare/v3.3.1...v3.3.2) (2026-12-20)

### Bug Fixes

* **air:** allow manual fan minimum tests during linked Autopilot forecasts ([365d402](https://github.com/hombee/hacs/commit/365d4021023b2d837c0a0489c00c69c3213930e3))

## [3.3.1](https://github.com/hombee/hacs/compare/v3.3.0...v3.3.1) (2026-12-20)

### Bug Fixes

* use native DeviceInfo registration and prevent managed lights from blocking HA restarts ([8c41ede](https://github.com/hombee/hacs/commit/8c41ede8f39f0de552edd334b6ad7e75b08086bc))

## [3.3.0](https://github.com/hombee/hacs/compare/v3.2.0...v3.3.0) (2026-12-20)

### Features

* **air:** soften pump starts and test PLC fan minima in 30-second steps ([facd70d](https://github.com/hombee/hacs/commit/facd70d06259e36377e477a7d95f2b361429c70d))

### Bug Fixes

* **air:** publish complete HEPA samples and skip unused filter slots ([09597ad](https://github.com/hombee/hacs/commit/09597adeac6d2113c38562990c96114b1fe66499))

## [3.2.0](https://github.com/hombee/hacs/compare/v3.1.0...v3.2.0) (2026-12-20)

### Features

* **air:** monitor filter condition and recover missing HEPA contacts ([c928044](https://github.com/hombee/hacs/commit/c928044bd16c6bb1c672c762ca187f1e1d020323))

## [3.1.0](https://github.com/hombee/hacs/compare/v3.0.0...v3.1.0) (2026-12-20)

### Features

* **air:** enable monitoring by default and add installation-aware HAI control ([3301a2b](https://github.com/hombee/hacs/commit/3301a2b48923e825a495b8336e4c7fec34d7bb98))

## [3.0.0](https://github.com/hombee/hacs/compare/v2.29.0...v3.0.0) (2026-12-20)

### ⚠ BREAKING CHANGES

* remove obsolete compatibility paths and update Home Assistant integration

### Code Refactoring

* remove obsolete compatibility paths and update Home Assistant integration ([1812c50](https://github.com/hombee/hacs/commit/1812c5082349ba42e785caadee9cc1418a5207d1))

## [2.29.0](https://github.com/hombee/hacs/compare/v2.28.0...v2.29.0) (2026-12-20)

### Features

* **air:** estimate supply airflow during defrost with pressure confirmation ([61a18aa](https://github.com/hombee/hacs/commit/61a18aac73b5eb722673b78568cb57b4f26fcb65))

## [2.28.0](https://github.com/hombee/hacs/compare/v2.27.0...v2.28.0) (2026-12-20)

### Features

* **air:** configure HAI equipment and pump channels, automate defrost and support units without CO₂ ([62d7fda](https://github.com/hombee/hacs/commit/62d7fda4f5f07ea0f28c5438519370c17b7e631e))

## [2.27.0](https://github.com/hombee/hacs/compare/v2.26.0...v2.27.0) (2026-12-18)

### Features

* **air:** binary heat pump MPC, continuous auto fans, full HVAC modes, and airflow limits ([3ba5340](https://github.com/hombee/hacs/commit/3ba5340e8b2ad82e40106d875bff141131b2c409))

## [2.26.0](https://github.com/hombee/hacs/compare/v2.25.1...v2.26.0) (2026-12-18)

### Features

* **air:** enforce full HAI control, block PLC writes, expose HAI config entities, and normalize UI ([800af55](https://github.com/hombee/hacs/commit/800af55e32f351e60a4257580dbfbe8fecb195b0))

## [2.25.1](https://github.com/hombee/hacs/compare/v2.25.0...v2.25.1) (2026-12-18)

### Bug Fixes

* **air:** remove manual_until pause from Air Intelligence ([234b5d7](https://github.com/hombee/hacs/commit/234b5d72226b65696112aee65806a246954d517f))

## [2.25.0](https://github.com/hombee/hacs/compare/v2.24.0...v2.25.0) (2026-12-17)

### Features

* **air:** start and stop the reversible pump with interlocked BMS season control ([65f8de0](https://github.com/hombee/hacs/commit/65f8de07df65a03dd0caca6acd6435b9b56dbfcb))

## [2.24.0](https://github.com/hombee/hacs/compare/v2.23.0...v2.24.0) (2026-12-17)

### Features

* **air:** expose revision-checked Intelligence configuration over WebSocket ([eb862ba](https://github.com/hombee/hacs/commit/eb862ba3956067e63ec920a554b8f8396ef428fe))

## [2.23.0](https://github.com/hombee/hacs/compare/v2.22.1...v2.23.0) (2026-12-17)

### Features

* **air:** coordinate quarter-hour HVAC demand with Autopilot ([424b484](https://github.com/hombee/hacs/commit/424b484dc3885935e5191953bac78f82f6844b09))

## [2.22.1](https://github.com/hombee/hacs/compare/v2.22.0...v2.22.1) (2026-12-17)

### Bug Fixes

* **air:** authorize automatic telemetry pairing after Intelligence activation ([e294adb](https://github.com/hombee/hacs/commit/e294adbcbc6dcd1d0c53c1d4e491ecc760634e84))

## [2.22.0](https://github.com/hombee/hacs/compare/v2.21.0...v2.22.0) (2026-12-17)

### Features

* **air:** optimize direct actuator control with a shared airflow and heat pump model ([77a5762](https://github.com/hombee/hacs/commit/77a5762b9ae96f0898b09f1615bcf5e0e8e8eddc))

## [2.21.0](https://github.com/hombee/hacs/compare/v2.20.0...v2.21.0) (2026-12-17)

### Features

* **autopilot:** automatically follow the linked energy installation across Home Assistant ([90e683c](https://github.com/hombee/hacs/commit/90e683c209640146fa8ae9404b7de99447297213))

## [2.20.0](https://github.com/hombee/hacs/compare/v2.19.0...v2.20.0) (2026-12-17)

### Features

* **energy:** add native power and energy sensors for Home Assistant labels ([c709b52](https://github.com/hombee/hacs/commit/c709b522a81a0325d934a4afacf4f6c4abfd12e4))

## [2.19.0](https://github.com/hombee/hacs/compare/v2.18.0...v2.19.0) (2026-12-17)

### Features

* **air:** add local Air Intelligence and move Hombee services to WebSockets ([bb1cee6](https://github.com/hombee/hacs/commit/bb1cee6bd253d450bc4724392d797403c541b92d))

## [2.18.0](https://github.com/hombee/hacs/compare/v2.17.1...v2.18.0) (2026-12-16)

### Features

* **air:** follow controller lead sensors and add optional panel diagnostics ([0dcda7b](https://github.com/hombee/hacs/commit/0dcda7bbb779f3f0e7c015bc5af2a4b9b8292551))

## [2.17.1](https://github.com/hombee/hacs/compare/v2.17.0...v2.17.1) (2026-12-14)

### Bug Fixes

* **media:** publish camera RTP before subscribing the first SFU viewer ([a0ae26c](https://github.com/hombee/hacs/commit/a0ae26cd72f0c4e27ac19abdbc1f8d36cc0bd8b3))

## [2.17.0](https://github.com/hombee/hacs/compare/v2.16.0...v2.17.0) (2026-12-14)

### Features

* enable Protect profiles and accelerate H.264 and H.265 media startup ([e8d9027](https://github.com/hombee/hacs/commit/e8d9027484f41fb233578c7ee74094205f642499))

## [2.16.0](https://github.com/hombee/hacs/compare/v2.15.0...v2.16.0) (2026-12-14)

### Features

* share Protect video over local WebRTC and Cloudflare Realtime ([2570dd1](https://github.com/hombee/hacs/commit/2570dd18f6a33ef81080c3f612f87addc179162f))

## [2.15.0](https://github.com/hombee/hacs/compare/v2.14.0...v2.15.0) (2026-12-14)

### Features

* enable Hombee without configuring optional hardware ([5605d9c](https://github.com/hombee/hacs/commit/5605d9c5cf413b2890b6efaa41a8a34bb3b05f8a))

## [2.14.0](https://github.com/hombee/hacs/compare/v2.13.2...v2.14.0) (2026-12-14)

### Features

* **protect:** center PTZ cameras on a point in the live frame ([d9894e9](https://github.com/hombee/hacs/commit/d9894e9d1d521e228bab6d8378de0ecd6fa606bc))

## [2.13.2](https://github.com/hombee/hacs/compare/v2.13.1...v2.13.2) (2026-12-14)

### Bug Fixes

* **protect:** omit invalid scale from relative PTZ moves ([b7cbabd](https://github.com/hombee/hacs/commit/b7cbabd0e18f29360df80c78a42a569c6936aab3))

## [2.13.1](https://github.com/hombee/hacs/compare/v2.13.0...v2.13.1) (2026-12-14)

### Bug Fixes

* **protect:** omit unavailable camera controls from settings ([9e567a0](https://github.com/hombee/hacs/commit/9e567a0baeeb4ca4ae0e1096d9d9dc42c745a2ae))

## [2.13.0](https://github.com/hombee/hacs/compare/v2.12.0...v2.13.0) (2026-12-14)

### Features

* **protect:** restore camera discovery and add manual PTZ controls ([db365a4](https://github.com/hombee/hacs/commit/db365a43c7947af7f688ac0f4099d74fe80e0187))

## [2.12.0](https://github.com/hombee/hacs/compare/v2.11.0...v2.12.0) (2026-12-14)

### Features

* **protect:** add camera controls, event history and private playback ([9d9913f](https://github.com/hombee/hacs/commit/9d9913f12520b857f595edd95f1251de6ceb5cfa))

## [2.11.0](https://github.com/hombee/hacs/compare/v2.10.3...v2.11.0) (2026-12-08)

### Features

* **autopilot:** add the household executor to Hombee ([e1f694e](https://github.com/hombee/hacs/commit/e1f694eb7b5d0036defc050a32f1947a39a670d9))

## [2.10.3](https://github.com/hombee/hacs/compare/v2.10.2...v2.10.3) (2026-12-07)

### Bug Fixes

* **air:** hide unsupported Standby setpoint edits ([9689e52](https://github.com/hombee/hacs/commit/9689e52c5984838505ad28a18a476c7eaaad61a1))

## [2.10.2](https://github.com/hombee/hacs/compare/v2.10.1...v2.10.2) (2026-12-07)

### Bug Fixes

* **air:** localize presets and follow configured fan gear ([cdd5939](https://github.com/hombee/hacs/commit/cdd593975ca81f08c050176846de19371aae13d3))

## [2.10.1](https://github.com/hombee/hacs/compare/v2.10.0...v2.10.1) (2026-12-07)

### Bug Fixes

* **doorbells:** ignore restored and stale transitions ([ac19c9a](https://github.com/hombee/hacs/commit/ac19c9a4914f299072e82692c37c43746a34e05b))

## [2.10.0](https://github.com/hombee/hacs/compare/v2.9.3...v2.10.0) (2026-12-07)

### Features

* publish fresh home alerts and observe personal rules ([11e2bf6](https://github.com/hombee/hacs/commit/11e2bf6051cb3ca3d65be1a08aff4cd3d23298ba))

## [2.9.3](https://github.com/hombee/hacs/compare/v2.9.2...v2.9.3) (2026-12-05)

### Bug Fixes

* **assist:** preserve confirmed action outcomes through silent replies ([58253e7](https://github.com/hombee/hacs/commit/58253e7d654596ddeaa08e9c8e14fa734e897bcc))

## [2.9.2](https://github.com/hombee/hacs/compare/v2.9.1...v2.9.2) (2026-12-04)

### Bug Fixes

* **assist:** handle asynchronous Live tools ([d33f0ef](https://github.com/hombee/hacs/commit/d33f0ef085c943e90ed8020977b816d56587825a))

## [2.9.1](https://github.com/hombee/hacs/compare/v2.9.0...v2.9.1) (2026-12-03)

### Bug Fixes

* preserve person links during invitation acceptance ([52ce074](https://github.com/hombee/hacs/commit/52ce0746edd32442a8f97a2c323560d77f9ed397))

## [2.9.0](https://github.com/hombee/hacs/compare/v2.8.1...v2.9.0) (2026-11-20)

### Features

* **voice:** stream conversations through Hombee Assist ([cf0ebe3](https://github.com/hombee/hacs/commit/cf0ebe318c51a2f783365af5d182a8aad8cc3aa4))

## [2.8.1](https://github.com/hombee/hacs/compare/v2.8.0...v2.8.1) (2026-11-12)

### Bug Fixes

* **voice:** route Assist failures to local device notices ([8ad452c](https://github.com/hombee/hacs/commit/8ad452c3233561870a3ccc64761a22aedca57bf0))

## [2.8.0](https://github.com/hombee/hacs/compare/v2.7.0...v2.8.0) (2026-11-11)

### Features

* **voice:** use authorized Hombee tools through the backend ([504a1c5](https://github.com/hombee/hacs/commit/504a1c52733e5863e6930147ce40876dcc05c213))

## [2.7.0](https://github.com/hombee/hacs/compare/v2.6.1...v2.7.0) (2026-11-08)

### Features

* **energy:** add official SolarEdge local telemetry and load policies ([f4b2615](https://github.com/hombee/hacs/commit/f4b2615c4ed8e428c5dcfdd050a8900a2adc8232))

## [2.6.1](https://github.com/hombee/hacs/compare/v2.6.0...v2.6.1) (2026-10-07)

### Bug Fixes

* **voice:** keep internal entities out of assistant exposure ([28269c3](https://github.com/hombee/hacs/commit/28269c3c2f67d97ac28557c1c57414aff72e21db))

## [2.6.0](https://github.com/hombee/hacs/compare/v2.5.0...v2.6.0) (2026-10-07)

### Features

* add revocable Hombee user invitations ([16bad2e](https://github.com/hombee/hacs/commit/16bad2e2cb410c04874576d1547a1f69cbc3a75e))

## [2.5.0](https://github.com/hombee/hacs/compare/v2.4.2...v2.5.0) (2026-10-04)

### Features

* **shelly:** add local discovery and generic RPC bridge ([ace4710](https://github.com/hombee/hacs/commit/ace4710b3a58c69a028d3c3224df0c66bd747cdc))

## [2.4.2](https://github.com/hombee/hacs/compare/v2.4.1...v2.4.2) (2026-09-29)

### Bug Fixes

* **assist:** normalize tool schemas for OpenAI compatibility ([ae677d8](https://github.com/hombee/hacs/commit/ae677d82fdb7013ddfeda4d3d7df9953aab9b91f))

## [2.4.1](https://github.com/hombee/hacs/compare/v2.4.0...v2.4.1) (2026-09-28)

### Bug Fixes

* **climate:** declare humidity step and document integration features ([fa48b6a](https://github.com/hombee/hacs/commit/fa48b6a2fc0a520bb82beaed3e424d638f6b01cb))

## [2.4.0](https://github.com/hombee/hacs/compare/v2.3.0...v2.4.0) (2026-09-28)

### Features

* **doorbells:** add generic notifications and entrance configuration ([bcf7a3f](https://github.com/hombee/hacs/commit/bcf7a3fb0cb94f7183e06be404dd65e82e94bc90))

## [2.3.0](https://github.com/hombee/hacs/compare/v2.2.0...v2.3.0) (2026-09-27)

### Features

* **assist:** reserve voice turns and repair connections ([6c5ac81](https://github.com/hombee/hacs/commit/6c5ac81634d0cfdb48a4f5055f33138d7cdc53a2))

## [2.2.0](https://github.com/hombee/hacs/compare/v2.1.2...v2.2.0) (2026-09-26)

### Features

* add Hombee Voice providers for native Assist ([5b98ec2](https://github.com/hombee/hacs/commit/5b98ec2b44589db1dc1f9717dc3b865be0353b49))

## [2.1.2](https://github.com/hombee/hacs/compare/v2.1.1...v2.1.2) (2026-09-13)

### Bug Fixes

* **lighting:** prevent color jumps at sunrise and sunset ([b118824](https://github.com/hombee/hacs/commit/b11882400e056870cfd2df98d90097c8992a3253))

## [2.1.1](https://github.com/hombee/hacs/compare/v2.1.0...v2.1.1) (2026-09-08)

### Bug Fixes

* **lighting:** assign room activity selectors to areas ([9a3e447](https://github.com/hombee/hacs/commit/9a3e4478ae2f33bbe95e9811e86e650663feab37))

## [2.1.0](https://github.com/hombee/hacs/compare/v2.0.1...v2.1.0) (2026-09-05)

### Features

* **lighting:** add adaptive brightness and MCP configuration API ([4747a9a](https://github.com/hombee/hacs/commit/4747a9a4187e98be54c4e924a2a2e5f2c53e9090))

## [2.0.1](https://github.com/hombee/hacs/compare/v2.0.0...v2.0.1) (2026-09-05)

### Bug Fixes

* preserve device areas and labels on new managed lights ([262e6ec](https://github.com/hombee/hacs/commit/262e6ecef0d139ffb974d5daf099c82313fd4b0c))

## [2.0.0](https://github.com/hombee/hacs/compare/v1.4.0...v2.0.0) (2026-09-05)

### ⚠ BREAKING CHANGES

* use the hombee domain and manage lighting automatically

### Features

* add managed logical lights ([0d23852](https://github.com/hombee/hacs/commit/0d238523f75611c17b89333cf71817cc42345e4f))
* use the hombee domain and manage lighting automatically ([5724f1b](https://github.com/hombee/hacs/commit/5724f1bc9dcca1d50dbe6b91934a10c1fe5c70d1))

### Bug Fixes

* use compatible conventional commits preset ([6eb6602](https://github.com/hombee/hacs/commit/6eb6602975bd3425ee32cf74be55644c3029e064))

## [1.4.0](https://github.com/hombee/hacs/compare/v1.3.0...v1.4.0) (2026-07-01)

## [1.3.0](https://github.com/hombee/hacs/compare/v1.2.0...v1.3.0) (2026-06-29)

## [1.2.0](https://github.com/hombee/hacs/compare/v1.1.0...v1.2.0) (2026-06-28)

## [1.1.0](https://github.com/hombee/hacs/compare/v1.0.3...v1.1.0) (2026-06-28)

### Features

* add full Hombee Air alarm mapping ([cdca7fa](https://github.com/hombee/hacs/commit/cdca7fabd25e18c553de172f820657ff02a4e6e8))

## [1.0.3](https://github.com/hombee/hacs/compare/v1.0.2...v1.0.3) (2026-06-28)

### Bug Fixes

* retain Hombee Air optimistic readbacks ([baccbf6](https://github.com/hombee/hacs/commit/baccbf6db151a8dbad9f4bab1ad469412b5d9477))

## [1.0.2](https://github.com/hombee/hacs/compare/v1.0.1...v1.0.2) (2026-06-21)

### Bug Fixes

* show Hombee as HACS author ([d0a10d1](https://github.com/hombee/hacs/commit/d0a10d15d0ef9a921d0485cd4e757db1a6dc87b7))

## [1.0.1](https://github.com/hombee/hacs/compare/v1.0.0...v1.0.1) (2026-06-21)

### Bug Fixes

* unify Hombee Air climate mode selection ([22845be](https://github.com/hombee/hacs/commit/22845be9c3225749b50a9870d7d3fa1b513194c1))

## 1.0.0 (2026-06-21)

### Features

* add Hombee Air HACS integration ([166e775](https://github.com/hombee/hacs/commit/166e775937aac0a8f7ed17ce8485ecad62aeb0fa))

### Bug Fixes

* use supported node for releases ([34c70d5](https://github.com/hombee/hacs/commit/34c70d5948ae1549de4508cd2830385b1f7db61e))
