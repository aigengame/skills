# Changelog

## [2.0.2](https://github.com/aigengame/skills/compare/v2.0.1...v2.0.2) (2026-12-22)


### Bug Fixes

* publish catalog website link in tagged release metadata ([#43](https://github.com/aigengame/skills/issues/43)) ([22fb5cf](https://github.com/aigengame/skills/commit/22fb5cfef86f2964e77f890d385bf8211acd74f6))

## [2.0.1](https://github.com/aigengame/skills/compare/v2.0.0...v2.0.1) (2026-12-19)


### Bug Fixes

* **colab-gpu:** clarify release responsibility for reused GPU sessions ([#39](https://github.com/aigengame/skills/issues/39)) ([d73cc74](https://github.com/aigengame/skills/commit/d73cc747af05883966f0d96f9068392bdf970246))

## [2.0.0](https://github.com/aigengame/skills/compare/v1.0.0...v2.0.0) (2026-12-19)


### ⚠ BREAKING CHANGES

* **colab-gpu:** Start the coordinator with start --run-dir and list route names in policy.order. Remove worker IDs from routes. The worker command, --local flag and mode fields are gone. Run reports identify each slot by its zero-based position.

### Features

* **colab-gpu:** acquire one Colab GPU with bounded parallel requests ([#34](https://github.com/aigengame/skills/issues/34)) ([8fc0c13](https://github.com/aigengame/skills/commit/8fc0c134b3a15c8fb9400328beb140020fe759bb))
* **colab-gpu:** add bounded two-stage keep-alive hold lease ([#37](https://github.com/aigengame/skills/issues/37)) ([4e5f3f4](https://github.com/aigengame/skills/commit/4e5f3f4c2757b9eaaf2efb08a30af81b7dfb7ff3))

## [1.0.0](https://github.com/aigengame/skills/compare/v0.2.0...v1.0.0) (2026-12-18)


### ⚠ BREAKING CHANGES

* **artifact-review:** Artifact reviews may now conclude Decline in addition to Pass and Changes required.

### Features

* **artifact-review:** add decline verdict for invalid premises ([#32](https://github.com/aigengame/skills/issues/32)) ([f9b2caa](https://github.com/aigengame/skills/commit/f9b2caabe0ef798b2e102b37477cfc00b77ca5ac))
* **artifact-review:** guard requirement authority and scope ([#31](https://github.com/aigengame/skills/issues/31)) ([a345b9e](https://github.com/aigengame/skills/commit/a345b9e6bdadf1234906d20d6a2fb8a9db695d43))
* **backtrace-review:** add first-principles recovery review skill ([#23](https://github.com/aigengame/skills/issues/23)) ([8eaf31d](https://github.com/aigengame/skills/commit/8eaf31dfb858271e97d07e34f56291531e3124b5))
* **backtrace-review:** distinguish complexity growth causes ([#28](https://github.com/aigengame/skills/issues/28)) ([4ff89cd](https://github.com/aigengame/skills/commit/4ff89cd1337afff291548e9edd242ac3720f1ac6))
* **entropy-review:** assess NFR-driven platformization ([#27](https://github.com/aigengame/skills/issues/27)) ([bb7dd91](https://github.com/aigengame/skills/commit/bb7dd91ef60971a14677fd9aacaa403b97a7d10f)), closes [#25](https://github.com/aigengame/skills/issues/25)
* **review-skills:** guard against requirement drift ([#29](https://github.com/aigengame/skills/issues/29)) ([ffed822](https://github.com/aigengame/skills/commit/ffed8229dee27e6a8e3d036427f3bb4854a5886b))


### Bug Fixes

* **review-skills:** enforce non-circular independent provenance across handle-review and artifact-review ([#33](https://github.com/aigengame/skills/issues/33)) ([58b94c2](https://github.com/aigengame/skills/commit/58b94c21e40e7ea9d628c9f8210fe87a6305aa00))

## [0.2.0](https://github.com/aigengame/skills/compare/v0.1.0...v0.2.0) (2026-09-07)


### Features

* **gda-blender-mcp:** add Blender asset workflow and helpers ([#21](https://github.com/aigengame/skills/issues/21)) ([300842b](https://github.com/aigengame/skills/commit/300842bb589ebf421b1193ffb6303f9c05e7bc01))

## 0.1.0 (2026-09-01)


### Features

* automate catalog releases ([819f330](https://github.com/aigengame/skills/commit/819f330cfd51b0af44b440486f06d76298c72cab))


### Bug Fixes

* bind releases to validated catalog revisions ([8af84f4](https://github.com/aigengame/skills/commit/8af84f412a01dc7de2de144599f31a3db4af207f))
* **catalog:** make release validation recoverable ([2c0f5d8](https://github.com/aigengame/skills/commit/2c0f5d864443638d6b3e51528d3bd0f2d238153c))
* set the initial catalog release version ([530ea8c](https://github.com/aigengame/skills/commit/530ea8ce5804f3d8e50029446e057918a42ed540))
