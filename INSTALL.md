# Установка vmctl

[Обзор](README.md) · [Использование](USE.md) · [Устройство программы](DEVELOPMENT.md)

Инструкция для нового Linux-хоста. Команды выполняются от `root`. Для режима с NetBox нужен доступный сервер NetBox 4.5+ и учётная запись его администратора.

## 1. Установка на HOST

### Подготовка хоста

Установите Python 3.11+, Git, QEMU/KVM, libvirt, `virsh`, `qemu-img` и инструменты Cloud Images. Пакеты выбираются по ОС **хоста**:

```bash
# Ubuntu / Debian:
apt install git python3 qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients virtinst xorriso iproute2 ovmf man-db

# Gentoo:
emerge --ask dev-vcs/git dev-lang/python app-emulation/qemu app-emulation/libvirt app-emulation/virt-manager dev-libs/libisoburn sys-apps/iproute2 sys-firmware/edk2 sys-apps/man-db

# Arch Linux:
pacman -S git python qemu-full libvirt virt-install libisoburn iproute2 edk2-ovmf man-db
```

В Gentoo `virt-install` входит в `app-emulation/virt-manager`; графический интерфейс не требуется, доступен USE `-gui`.

Включите аппаратную виртуализацию и запустите штатные службы libvirt дистрибутива (`libvirtd` либо модульные службы `virtqemud` и сокеты). Создайте постоянный Linux-мост, например `br0`, подключённый к сети ВМ. Настройте его адреса, маршрутизацию и при необходимости VLAN средствами ОС хоста.

```bash
test -c /dev/kvm
virsh -c qemu:///system list --all
ip link show br0
mkdir -p /var/lib/libvirt/images /var/lib/libvirt/images-ro
```

### Установка программы

```bash
git clone https://github.com/webrocket-am/vmctl.git /opt/vmctl
cd /opt/vmctl
cp config.example.toml config.toml
chmod 600 config.toml
ln -s /opt/vmctl/vmctl /usr/local/bin/vmctl
mkdir -p /usr/local/share/man/man1
ln -s /opt/vmctl/man/man1/vmctl.1 /usr/local/share/man/man1/vmctl.1
mkdir -p local
```

В `config.toml` задайте `host.libvirt_uri = "qemu:///system"`, существующий `storage.directory` и `network.bridge`. Профили `[hardware.*]` содержат `vcpus`, `memory_mb`, `disk_gb`. Полный образец — [config.example.toml](config.example.toml). Python-зависимостей вне стандартной библиотеки нет.

```bash
vmctl check
vmctl list
LANG=C.UTF-8 man vmctl
```

Для Cloud Images должны находиться `virt-install`, `xorriso`, `ip` и одна из `xorrisofs`/`genisoimage`/`mkisofs`; нужна UEFI firmware OVMF/EDK II. `check` сообщает об отсутствующих cloud-инструментах ненулевым кодом. Firmware и загрузка выбранного образа проверяются при создании и первом запуске ВМ.

Для работы без NetBox оставьте `netbox.key` в конфигурации пустым, не создавайте файл `netbox.key` и не задавайте `NETBOX_TOKEN`. Затем переходите к [локальному режиму](USE.md#работа-без-netbox).

## 2. Подготовка NetBox

### Хост и сеть

Создайте объекты в следующем порядке:

1. **Site**, **Manufacturer**, **Device Type**, **Device Role** гипервизора и **Cluster Type**, например `QEMU-KVM`.
2. **Cluster**, например `kvm-a`, и **Device** `hypervisor-01` с нужными Site/Type/Role. Назначьте Device этому Cluster.
3. Пользователя `vmctl-hypervisor-01` и отдельный **Owner** хоста. В Owner включите именно пользователя хоста и назначьте этот Owner Device. Группа `vmctl-hosts`, её права и членство пользователя настраиваются скриптом ниже.
4. На Device вручную создайте интерфейс `br0` с **Type = Bridge**. Имя должно совпадать с Linux-мостом и `network.bridge`. Для каждого другого используемого моста создайте такую же запись.
5. Тег со slug **`vmctl-managed`**, разрешённый для **DCIM → Interface** и **VPN → L2VPN**.
6. **VLAN Group** со Scope **конкретного Cluster `kvm-a`**, VLAN реального сегмента в этой группе и IPv4/IPv6 **Prefixes**, связанные с тем же объектом VLAN. У VLAN укажите Site хоста; на Bridge — **Mode = Access**, **Untagged VLAN = этот VLAN**. Выберите нужный VRF префиксов, если он используется.

VLAN Group создаётся для конкретного кластера, а не для его типа. VID задаётся по реальной сети и не выводится из имени моста. Для многосайтового сегмента согласуйте Scope/Site и доступность VLAN в UI/API. Без VLAN подключение ВМ работает, но список префиксов не показывается.

VM Interfaces, MAC, Device TAP, EPL и две терминации каждого подключения создаёт `prepare`. Общие мосты, VLAN и префиксы готовит администратор; конкретные IP назначаются в IPAM при создании ВМ.

### Данные для cloud-init

1. Создайте **Contact Role** со slug **`coreroot`**.
2. Создайте **Custom Field** с техническим именем **`sshpublickey`**, типом **Long text** и Object Type **Tenancy → Contact**.
3. Создайте Contacts администраторов, запишите публичные SSH-ключи в `sshpublickey` — по одному ключу на строку. Назначьте Contacts кластеру или Device с ролью `coreroot`. Дополнительные назначения конкретной ВМ выполняются после `prepare`.
4. Создайте активный **Config Context**, назначенный конкретному Cluster, с общими начальными настройками. Например, заменив адреса своими:

```json
{
  "vmctl": {
    "cloud_init": {
      "dns_servers": ["192.0.2.53"],
      "search_domains": ["example.org"],
      "network": {
        "br0": {"gateway4": "192.0.2.1", "gateway6": null}
      }
    }
  }
}
```

`gateway6: null` отключает поиск IPv6-шлюза; для IPv6-маршрутизации укажите реальный шлюз. Пароль консоли, индивидуальные настройки ВМ и приоритет Context описаны в [USE.md](USE.md#настройки-первого-запуска).

### Права API

Запустите [netbox_permissions.py](netbox_permissions.py) из каталога проекта с **административным API-токеном NetBox** (для superuser с Write enabled). Подставьте адрес сервера и имя созданного пользователя хоста:

```bash
cd /opt/vmctl
python3 netbox_permissions.py --url https://netbox.example.org --user vmctl-hypervisor-01 --dry-run
python3 netbox_permissions.py --url https://netbox.example.org --user vmctl-hypervisor-01
```

Скрипт запросит административный токен скрытым вводом. Для автоматического запуска доступны `NETBOX_ADMIN_TOKEN` или `--token-file /путь/admin.key` с правами `600`. URL можно брать из `config.toml`, опустив `--url`; обычные `netbox.key` и `NETBOX_TOKEN` для этой операции не используются.

Создаются группа `vmctl-hosts` и 16 именованных правил, пользователь включается в группу. Повторный запуск обновляет эти правила без дубликатов и позволяет продолжить частично выполненную настройку. Другую группу задаёт `--group`, нескольких пользователей — повторяющийся `--user`.

Каталог Constraints и поведение при существующих ручных правилах — в [DEVELOPMENT.md](DEVELOPMENT.md#права-и-видимость-объектов). Правила `coreroot` дают чтение участвующих Contacts всех хостов. Для показа имён конкретных Config Contexts можно добавить `--context-id 11 --context-id 12` с их ID; сами настройки применяются и без этого дополнительного права.

### Подключение хоста

Создайте пользователю хоста API-токен v2 с **Write enabled**. В `/opt/vmctl/config.toml` заполните:

```toml
[netbox]
url = "https://netbox.example.org"
key = ""
device = "hypervisor-01"
site = "site-a" # Slug Site; можно оставить пустым при уникальном имени Device.
tenant = ""
```

Сохраните токен в `/opt/vmctl/netbox.key` и выполните `chmod 600 /opt/vmctl/netbox.key`. У каждого хоста собственные пользователь, Owner и токен; группа и её правила общие.

```bash
vmctl check
vmctl list
```

`check` подтверждает базовый доступ к Device и ВМ. Полный сетевой и cloud-init сценарий проверяется при [создании первой ВМ](USE.md#создание-вм-с-netbox): `prepare` → `network` → назначение IP → `--dry-run create` → `create` → `start`.
