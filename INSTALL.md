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
3. Пользователя `vmctl-hypervisor-01`, группу `vmctl-hosts` и отдельный **Owner** хоста. В Owner включите именно пользователя хоста и назначьте этот Owner Device. Включите пользователя в группу `vmctl-hosts`.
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

В **Admin → Authentication → Permissions** создайте для группы `vmctl-hosts` следующие правила. `CRUD` означает `view, add, change, delete`; Constraints — JSON с двойными кавычками.

| Object Types | Действия | Constraints |
| --- | --- | --- |
| `dcim.device` | view | `{"owner__users":"$user"}` |
| `virtualization.virtualmachine` | CRUD | `{"device__owner__users":"$user"}` |
| `virtualization.virtualdisk`, `virtualization.vminterface` | CRUD | `{"virtual_machine__device__owner__users":"$user"}` |
| `dcim.macaddress` | CRUD | `{"vminterface__virtual_machine__device__owner__users":"$user"}` |
| `ipam.ipaddress` | view | `[{"vminterface__virtual_machine__device__owner__users":"$user"},{"interface__device__owner__users":"$user"}]` |
| `dcim.interface` | view | `{"device__owner__users":"$user"}` |
| `dcim.interface` | add, change, delete | `{"device__owner__users":"$user","type":"virtual"}` |
| `vpn.l2vpn` | CRUD | `{"owner__users":"$user","type":"epl"}` |
| `vpn.l2vpntermination` | view | `[{"l2vpn__owner__users":"$user"},{"interface__device__owner__users":"$user"},{"vminterface__virtual_machine__device__owner__users":"$user"}]` |
| `vpn.l2vpntermination` | add, change, delete | `{"l2vpn__owner__users":"$user","l2vpn__type":"epl"}` |
| `extras.tag` | view | `{"slug":"vmctl-managed"}` |
| `ipam.vlan` | view | `{"interfaces_as_untagged__device__owner__users":"$user"}` |
| `ipam.vlangroup` | view | `{"vlans__interfaces_as_untagged__device__owner__users":"$user"}` |
| `ipam.prefix` | view | `{"vlan__interfaces_as_untagged__device__owner__users":"$user"}` |
| `tenancy.contactassignment` | view | `{"role__slug":"coreroot"}` |
| `tenancy.contact` | view | `{"assignments__role__slug":"coreroot"}` |

Правила `coreroot` разрешают читать участвующие Contacts всех хостов. Вариант с изоляцией по конкретным ID и объяснение остальных ограничений — в [DEVELOPMENT.md](DEVELOPMENT.md#права-и-видимость-объектов). Для отображения имён Config Contexts в сводке можно отдельно разрешить `view extras.configcontext`; сами настройки применяются и без этого права.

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
