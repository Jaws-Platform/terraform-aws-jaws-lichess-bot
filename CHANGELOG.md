# Changelog

## [0.5.0](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.4.0...v0.5.0) (2026-12-14)


### ⚠ BREAKING CHANGES

* **container-instance:** replace stopped containers and restore without the rejected image ([#28](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/28))

### Features

* **container-instance:** replace stopped containers and restore without the rejected image ([#28](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/28)) ([048306d](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/048306de563ab359ac803ac1649f7f916e1555d3))

## [0.4.0](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.3.0...v0.4.0) (2026-12-13)


### ⚠ BREAKING CHANGES

* **container-instance:** run the check an image names on an offline governed host ([#26](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/26))

### Features

* **container-instance:** run the check an image names on an offline governed host ([#26](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/26)) ([6558631](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/655863109c6988e00b31466e36baf9fc30bcbd84))

## [0.3.0](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.2.0...v0.3.0) (2026-12-11)


### Features

* **container-instance:** add a governed lichess bot host adapter ([b347fa1](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/b347fa1d726ff0e163c79f02ff29141fd5fe446a))

## [0.2.0](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.1.4...v0.2.0) (2026-11-26)


### Features

* **ecr-repository:** let named tags move, and keep the image each one names ([#18](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/18)) ([e101eec](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/e101eecd54a5cb727cc6b270f17fad82aa1f2ae2))

## [0.1.4](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.1.3...v0.1.4) (2026-11-22)


### Bug Fixes

* **container-instance:** grant the SSM agent its own calls instead of the managed policy ([#15](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/15)) ([f2d01e2](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/f2d01e29db055173349a28951fe4dd5680281164))

## [0.1.3](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.1.2...v0.1.3) (2026-11-22)


### Bug Fixes

* **container-instance:** stop replacing a stopped instance over its public ip read-back ([#13](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/13)) ([ab1e61c](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/ab1e61c2a1ec387edd25b6857f93ba87169706dd))

## [0.1.2](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.1.1...v0.1.2) (2026-11-20)


### Bug Fixes

* name the organization Jaws-Platform in addresses and links ([#10](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/10)) ([9997833](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/999783365f58ea573c2e1387c75d603ca52d68f7))

## [0.1.1](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/compare/v0.1.0...v0.1.1) (2026-11-20)


### Bug Fixes

* move the registry address and links to the Jaws-Platform organization ([#6](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/6)) ([23e53d8](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/23e53d866720bd22be634e814ffd0ba6124db3b8))
* use the lowercase jaws-platform namespace in addresses and links ([#7](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/issues/7)) ([92b20a8](https://github.com/Jaws-Platform/terraform-aws-jaws-lichess-bot/commit/92b20a8654f4b191b71da280b49958b955f5ba38))

## 0.1.0 (2026-11-20)


### Features

* add the container instance and ecr repository modules and the bot root module ([#4](https://github.com/jwallace145/terraform-aws-jaws-lichess-bot/issues/4)) ([961bfc3](https://github.com/jwallace145/terraform-aws-jaws-lichess-bot/commit/961bfc37c20d2503a7e33f74fbba95ace7d33c3d))
