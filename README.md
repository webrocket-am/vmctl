# vmctl

Управление виртуальными машинами libvirt/KVM на отдельном Linux-хосте: создание из ISO и Cloud Images Ubuntu, Debian и Arch Linux, диски, сеть, питание, консоль и проверки.

С NetBox описание ВМ и требуемое состояние хранятся в NetBox. Без API-ключа vmctl работает локально. Каждый хост независим; фоновой синхронизации нет.

## Документация

- [INSTALL.md](INSTALL.md) — установка на чистый хост, создание сущностей и настройка прав в NetBox.
- [USE.md](USE.md) — создание первой ВМ и повседневная работа.
- [DEVELOPMENT.md](DEVELOPMENT.md) — архитектура, модели данных, алгоритмы, совместимость и тестирование.

## Рабочий цикл с NetBox

```text
prepare ФАЙЛ.toml → настройка IP/Contacts/Context в NetBox → create ИМЯ → start ИМЯ
```

`prepare` создаёт запись и компоненты в NetBox. `create` развёртывает новую локальную ВМ; cloud images и cloud-init seed создаются только здесь. `sync` применяет изменения к уже существующей ВМ. `resize` выключает ВМ, увеличивает диски до размеров из NetBox и запускает заново.

Сеть описывается штатными объектами NetBox: **VM Interface ↔ EPL ↔ Device TAP → Bridge → VLAN → Prefixes**. Конкретные IP назначаются администратором в IPAM.

Удаление разделено: `delete local` удаляет локальную ВМ и откладывает диски в датированные `.purge`-файлы; `delete netbox` удаляет её учёт в NetBox; `purge` окончательно очищает отложенные диски.

Требования: Linux/KVM, Python 3.11+, libvirt, `virsh`, `qemu-img`, сетевой мост. Для режима NetBox — NetBox 4.5+. Состав пакетов и начальная настройка — в [INSTALL.md](INSTALL.md).

Справка: `vmctl -h`, `vmctl КОМАНДА -h`, `man vmctl`. Примеры запросов: [examples/](examples/).
