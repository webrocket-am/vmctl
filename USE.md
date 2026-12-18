# Использование vmctl

[Обзор](README.md) · [Установка](INSTALL.md) · [Устройство программы](DEVELOPMENT.md)

Хост, сеть и NetBox должны быть подготовлены по [INSTALL.md](INSTALL.md). Команды выполняются на гипервизоре от `root`. Ниже имя новой ВМ — `guest`; замените его своим.

Синтаксис: `vmctl [--config ФАЙЛ] [--dry-run] КОМАНДА ...`. `--dry-run` ставится перед командой и показывает план без записи. Полная CLI-справка: `man vmctl`, `vmctl КОМАНДА -h`.

## Создание ВМ с NetBox

### 1. Подготовьте запрос и образ

Сохраните готовый cloud image в `/var/lib/libvirt/images-ro` и выберите пример:

| ОС | Образ | Запрос |
| --- | --- | --- |
| Ubuntu Server 26.04 | [server-cloudimg-amd64v3](https://cloud-images.ubuntu.com/releases/resolute/release/) | [ubuntu-cloud.toml](examples/ubuntu-cloud.toml) |
| Debian 13 | [genericcloud-amd64 или generic-amd64](https://cloud.debian.org/images/cloud/trixie/latest/) | [debian-cloud.toml](examples/debian-cloud.toml) |
| Arch Linux | [cloudimg](https://fastly.mirror.pkgbuild.com/images/latest/) | [arch-cloud.toml](examples/arch-cloud.toml) |
| Установка с ISO | ISO выбранной ОС | [ubuntu-iso.toml](examples/ubuntu-iso.toml) |

Debian `nocloud` не запускает cloud-init; используйте `generic`/`genericcloud`. Для Arch нужен `cloudimg`. Ubuntu `amd64v3` требует CPU с поддержкой x86-64-v3.

```bash
cd /opt/vmctl
cp examples/ubuntu-cloud.toml local/guest.toml
```

Отредактируйте `[vm]` в `local/guest.toml`:

```toml
[vm]
name = "guest"
description = "Application server"
source = "cloud_image"
hardware = "small"
image = "/var/lib/libvirt/images-ro/ubuntu-26.04-server-cloudimg-amd64v3.img"
```

`hardware` выбирает профиль из `config.toml`. Вместо него можно задать `vcpus`, `memory_mb`, `disk_gb` явно. Размер диска должен быть не меньше virtual size образа. Для ISO используйте `source = "iso"` и `iso = "/полный/путь/installer.iso"` вместо `image`. Дистрибутив определяется образом; параметр `software` не используется.

### 2. Создайте описание в NetBox

```bash
vmctl --dry-run prepare local/guest.toml
vmctl prepare local/guest.toml
vmctl network guest
```

`prepare` создаёт ВМ со статусом `planned`, UUID в Serial, диск, `eth0` с MAC и подключение **VM Interface ↔ EPL ↔ Device TAP → Bridge**. Показываются VLAN и связанные префиксы. После этого параметры ВМ редактируются в NetBox.

В NetBox:

1. Назначьте статические IPv4/IPv6 **с префиксами** гостевому VM Interface. Конкретные адреса выберите в IPAM из префиксов, показанных `network`. Primary IP ВМ выбирается при необходимости дополнительно к назначению на интерфейс.
2. Проверьте Contacts `coreroot` на кластере/Device; при необходимости назначьте дополнительные Contacts ВМ. Для cloud image нужен хотя бы один публичный ключ root.
3. Задайте индивидуальные [настройки первого запуска](#настройки-первого-запуска) и [дисплей](#дисплей), если общие значения не подходят. Сохраняйте остальные поля Context, созданные `prepare`.

### 3. Разверните и запустите ВМ

```bash
vmctl --dry-run create guest
vmctl create guest
vmctl start guest
vmctl check guest
```

**Только `create` развёртывает cloud image и создаёт cloud-init seed.** Команда определяет выключенную ВМ и переводит `planned` в `staged`; `start` запускает её и отмечает `active`. Сводка `create` показывает ресурсы, источники настроек, сеть и число ключей без самих ключей и паролей.

Для cloud image дождитесь первого запуска, подключитесь своим приватным ключом через `ssh root@АДРЕС` и проверьте внутри гостя `cloud-init status --wait`, `ip address`, `ip route`, `ip -6 route`. Cloud-init задаёт hostname, статическую сеть, ключи root и расширяет корневую ФС. При создании из ISO после `start` выполните установку ОС через её консоль/дисплей.

## Настройки первого запуска

Начальные параметры cloud image задаются в `vmctl.cloud_init`. Общие значения находятся в Config Context кластера; индивидуальные — в Local Context Data ВМ. Добавляйте поля к существующему `vmctl`, сохраняя источник образа, хранилище и дисплей:

```json
{
  "vmctl": {
    "cloud_init": {
      "root_password": "ЗАМЕНИТЕ_СВОИМ_ПАРОЛЕМ",
      "dns_servers": ["192.0.2.53"],
      "search_domains": ["example.org"],
      "network": {
        "eth0": {"gateway4": "192.0.2.1", "gateway6": null}
      }
    }
  }
}
```

- Приоритет: итоговый Context ВМ/кластера → Context Device → локальный Context ВМ; последний переопределяет предыдущие значения.
- Ключ `network` — имя VM Interface или моста. Запись по NIC приоритетнее записи по мосту. DNS/search domains можно переопределять внутри NIC. IP читаются из IPAM; DHCP и IPv6 RA отключены.
- Отсутствующий gateway ищется в однозначном default route хоста через этот мост с подходящим next-hop. Адрес моста сам по себе шлюзом не считается. `gateway4: null` / `gateway6: null` отключает поиск. Поддерживается один default route каждого семейства на ВМ.
- Ключи root собираются из Contacts `coreroot` ВМ, Device и кластера. Дополнительные ключи можно задать списком `root_ssh_authorized_keys` внутри `cloud_init` ВМ.
- Непустой `root_password` задаёт пароль консоли; отсутствие поля или `""` выбирает пустой пароль после завершения cloud-init. SSH использует только ключи. Пароль хранится открытым текстом в Context и seed.

Эти настройки применяются при первом запуске. Для уже созданного гостя меняйте сеть, ключи и пароль внутри ОС; `sync` не пересоздаёт seed.

## Консоль

```bash
vmctl console guest
```

Команда интерактивно подключается к последовательной консоли работающей ВМ через `virsh console`, используя `host.libvirt_uri` из конфигурации. Работает напрямую с libvirt, доступ к NetBox не требуется. Выход — **`Ctrl+]`**. Для приглашения login в госте должна быть настроена последовательная консоль.

Для cloud image login — `root`, пароль задаётся настройкой первого запуска. До выполнения cloud-init пароль root заблокирован. Для проверки в госте: `passwd -S root` (`P` — задан, `NP` — пустой, `L` — заблокирован).

## Дисплей

В Local Context Data ВМ задайте `vmctl.display`, например:

```json
{"vmctl":{"display":{"type":"vnc","listen":"127.0.0.1","port":"auto"}}}
```

Доступны `vnc`, `spice`, `none`. `listen` — IP **хоста**, `port` — `"auto"` либо 5900–65535. Для внешнего адреса нужен `password`; у VNC максимум 8 байт. Фактический URL/порт показывает `vmctl list`; к loopback-дисплею подключайтесь через SSH-туннель. Изменения существующей ВМ применяются через `sync` и следующий запуск.

## Проверки и изменение ВМ

```bash
vmctl list
vmctl check guest
vmctl network guest
vmctl audit
vmctl cat guest
vmctl cat guest --live
```

`check guest` сравнивает **NetBox → постоянный XML следующего запуска → работающую ВМ**. Различия отмечаются `!`; ожидающие запуска настройки — `PENDING RESTART`. `network` показывает подключения и пулы только из NetBox, в том числе до создания локальной ВМ. `audit` проверяет все ВМ хоста и возвращает ненулевой код при пропусках или расхождениях. `cat` и `check guest` могут показывать пароль дисплея.

### Где менять параметры

| Параметр | Место изменения |
| --- | --- |
| vCPU, память, Description | Поля Virtual Machine в NetBox |
| Диски | Virtual Disks: Size в МиБ, полный путь в Description |
| MAC гостя | Primary MAC нужного VM Interface |
| TAP и мост | Device Interface TAP: имя и Bridged Interface; связь с VM Interface задаёт EPL |
| Дисплей | Local Context Data ВМ → `vmctl.display` |
| IP, шлюзы, DNS, ключи и пароль внутри созданного гостя | Настройки ОС гостя; IPAM поддерживайте согласованным |
| Питание | Статус `active`/`offline` в NetBox и `sync` либо команды `start`/`shutdown` |
| Автозапуск | **Start on boot = On/Off** в NetBox и `sync` либо команды `autostart`/`autostart-off` |

После изменения поддерживаемых параметров в NetBox:

```bash
vmctl --dry-run sync guest
vmctl sync guest
vmctl check guest
# В окно обслуживания:
vmctl shutdown guest
vmctl start guest
```

`sync` обновляет постоянный XML существующей ВМ; при работающей ВМ изменения XML ждут полного выключения и запуска. `reboot` перезапускает гостя с текущими ресурсами. Для увеличения существующих дисков используется отдельная команда `resize`. `sync` не переносит их файлы и не развёртывает отсутствующую ВМ. Статусы `active`/`offline` при синхронизации управляют питанием.

**Start on boot = On/Off** синхронизируется с автозапуском libvirt при каждом `sync`, даже если XML уже согласован. Флаг применяется сразу к работающей или выключенной ВМ, без перезапуска; dry-run показывает нужную команду. Значение **Last State** не поддерживается — выберите On или Off.

## Увеличение дисков

В NetBox увеличьте **Size нужных Virtual Disks**. Значения задаются в МиБ: например, 40 ГиБ = 40960 МиБ. Затем на гипервизоре:

```bash
vmctl --dry-run resize guest
vmctl resize guest
vmctl check guest
```

`resize` проверяет все диски, штатно выключает ВМ (ожидание до 60 секунд), увеличивает образы через `qemu-img`, проверяет ёмкости и запускает ВМ. После запуска статус NetBox — `active`. ВМ, которая была выключена до операции, также запускается после роста. Если все размеры уже совпадают, команда заканчивается без остановки/запуска. Меньший размер любого диска отклоняет всю операцию **до выключения**.

Поддерживаются отдельные файловые образы **qcow2/raw**, подключённые к этой ВМ и зарегистрированные в NetBox. ISO/CD-ROM исключены. Snapshot/backing chains, общие диски, readonly-образы и block/network backends отклоняются. Команда выполняется на самом гипервизоре с локальным libvirt URI; набор дисков NetBox, постоянного и живого XML должен совпадать.

При частичном сбое план остаётся в `state/resize/guest.json`. ВМ может остаться выключенной; исправьте причину и повторите **ту же `resize guest`** с прежними целевыми размерами. Уже увеличенные диски повторно не растут. Незавершённый resize блокирует обычные изменяющие команды для этой ВМ до продолжения операции. Принудительное выключение не выполняется.

После запуска проверьте и при необходимости расширьте разделы, LVM и файловые системы внутри гостя. `resize` проверяет ёмкость виртуальных дисков, а не размер смонтированной ФС. Перезапуск использует существующий постоянный XML, включая ранее подготовленные изменения.

## Диски и NIC

Для изменения компонентов выключите ВМ:

```bash
vmctl shutdown guest
vmctl disk add guest data --size-gb 20
vmctl nic add guest backup --bridge br0
vmctl start guest
```

`nic add` создаёт VM Interface/MAC и его TAP/EPL. Дополнительный мост должен быть подготовлен в Linux и NetBox. Адреса нового NIC назначаются вручную; сеть внутри существующего гостя настраивается отдельно.

```bash
vmctl shutdown guest
vmctl disk remove guest data
# Снимите IP с backup в NetBox перед удалением NIC:
vmctl nic remove guest backup
vmctl start guest
```

`disk remove` сохраняет файл. Его флаг `--purge` удаляет управляемый файл; загрузочный/последний диск удалить нельзя. `sync guest --purge` также может очищать исключённые компоненты при выключенной ВМ.

## Остальные команды

| Команда | Назначение |
| --- | --- |
| `vmctl autostart guest` / `autostart-off guest` | Включить/выключить запуск вместе с хостом |
| `vmctl shutdown guest --force` | Немедленное выключение без ожидания ОС |
| `vmctl reboot guest` | Перезагрузка гостя |
| `vmctl --dry-run sync` / `vmctl sync` | Обработать все ВМ Device хоста |
| `vmctl --dry-run adopt guest` / `vmctl adopt guest` | Импортировать фактическое состояние существующей локальной ВМ в NetBox |

Полный `adopt` переносит также дисплей, питание и ресурсы. Направление обмена — **libvirt → NetBox**; это отдельная операция от `sync`. Алгоритм импорта и сетевые флаги описаны в [DEVELOPMENT.md](DEVELOPMENT.md#импорт-и-сетевая-миграция).

## Удаление

```bash
vmctl shutdown guest
vmctl --dry-run delete local guest
vmctl delete local guest
# Снимите IP со всех VM Interfaces в NetBox:
vmctl --dry-run delete netbox guest
vmctl delete netbox guest
# Проверьте все отложенные диски текущего хранилища:
vmctl --dry-run purge
vmctl purge
```

- `delete local` снимает определение выключенной ВМ и переименовывает её рабочие диски в `диск.qcow2.<UTC-метка>.purge`. Seed/NVRAM/состояние очищаются; запись NetBox и IP сохраняются. Команда работает независимо от NetBox.
- `delete netbox` удаляет только учёт ВМ и её управляемые TAP/EPL. Общие Bridge/VLAN/Prefixes и снятые IP-объекты сохраняются. Локальный домен и файлы не меняются.
- `purge` окончательно удаляет **все** датированные `.purge`-файлы текущего `storage.directory`, независимо от возраста и ВМ. Подключённые файлы и незавершённое локальное удаление блокируют очистку.

После частичного сбоя удаления повторите ту же команду: состояние позволяет продолжить операцию.

## Работа без NetBox

В этом режиме нет ключа NetBox ни в конфигурации, ни в файле, ни в `NETBOX_TOKEN`.

```bash
cd /opt/vmctl
cp examples/ubuntu-iso.toml local/guest.toml
# Задайте name="guest", hardware и существующий путь iso.
vmctl --dry-run create local/guest.toml
vmctl create local/guest.toml
vmctl start guest
vmctl check guest
```

`create` принимает TOML; `prepare` не требуется. Для локального cloud image нужен собственный абсолютный путь `user_data` в запросе с ключами и настройкой сети. Диски, NIC, питание, `delete local` и `purge` обслуживаются локально. Постоянный XML можно редактировать через `virsh edit guest`; изменения применяются после выключения и запуска.

## Ошибки и обновление

Читайте строку `Что сделать:`. При ошибке изменения существующей ВМ сверьте NetBox и `vmctl check guest`, затем повторите `--dry-run sync guest`. При ошибке создания проверяйте `--dry-run create guest` и оставшиеся диск/seed/состояние: существующий cloud-диск автоматически не перезаписывается. Для проверки прав Contacts и API есть [диагностика](DEVELOPMENT.md#проверка-api-под-токеном-хоста).

Массовые `sync`/`adopt` продолжают работу после ошибки отдельной ВМ и возвращают ненулевой код при любой ошибке. Фоновых операций нет.

Обновление программы: `cd /opt/vmctl && git pull --ff-only && vmctl check`.
