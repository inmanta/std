# std module

The standard library of the Inmanta language. It holds the base entities that every resource extends, types that
validate attribute values, and the plugins that models use most: templates, files, environment variables, passwords,
facts and references. Every model and module imports `std` without an `import` statement.

| Part                                                                 | Use                                                              |
| -------------------------------------------------------------------- | ---------------------------------------------------------------- |
| `std::Resource`, `std::PurgeableResource`, `std::ManagedResource`    | Base entities of a resource that an agent deploys                |
| `std::DiscoveryResource`                                             | Base entity of a resource that discovers what is not managed yet |
| `std::ResourceSet`                                                   | A group of resources that a partial compile updates together     |
| Types such as `std::ipv4_address`, `std::datetime`, `std::port`      | Validate the value of an attribute                               |
| Plugins such as `std::template`, `std::create_environment_reference` | Templates, files, secrets, facts and helpers for strings and IPs |
| `std::Host`, `std::OS`, `std::HostGroup`                             | A server with an IP address, for modules that manage servers     |
| `std::testing::NullResource`                                         | A resource that does nothing, for tests and examples             |

## Define a resource

A resource is an entity that an agent deploys. Extend the base entities of `std` to get the attributes that the
orchestrator and the handlers understand:

- `std::Resource`: `send_event` and `receive_events`, which control whether a deploy notifies the resources that
  depend on it, and `report_only`, to report a difference as non-compliant without changing anything.
- `std::PurgeableResource`: `purged`, set it to `true` to remove what the resource manages, and `purge_on_delete`, to
  remove it when it is no longer in the model.
- `std::ManagedResource`: `managed`, set it to `false` to leave what the resource manages untouched.

```inmanta
entity IpReservation extends std::PurgeableResource, std::ManagedResource:
    """
        A reservation of an IP address for a user.

        :attr address: The reserved address.
        :attr user: The user the address is reserved for, as `Name <email>`.
        :attr since: When the address was reserved.
        :attr agentname: The agent that deploys the reservation.
    """
    std::ipv4_address address
    std::name_email user
    std::datetime since
    string agentname
end

implement IpReservation using std::none

IpReservation(
    address="192.0.2.10",
    user="Jane Doe <jane.doe@example.com>",
    since="2026-12-01T09:00:00",
    agentname="ipam",
)
```

The Python side of the module registers the resource, with the attribute that identifies it and the attribute that
names its agent. The orchestrator starts that agent by itself. A handler then deploys the resource: see
[Handlers](https://docs.inmanta.com/inmanta-service-orchestrator/latest/model_developers/handlers.html).

```python
from inmanta import resources


@resources.resource("my_module::IpReservation", id_attribute="address", agent="agentname")
class IpReservation(resources.PurgeableResource, resources.ManagedResource):
    fields = ("address", "user", "since")
```

To remove the reservation, set `purged=true` on the same resource. With `purge_on_delete=true`, it is removed as soon
as it is no longer in the model.

## Types

`std` defines types for the values that models validate most often. Use them as the type of an attribute:

| Types                                                                    | Values                                   |
| ------------------------------------------------------------------------ | ---------------------------------------- |
| `ipv4_address`, `ipv6_address`, `ipv_any_address`                        | An IP address                            |
| `ipv4_interface`, `ipv6_interface`, `ipv_any_interface`                  | An IP address with its prefix length     |
| `ipv4_network`, `ipv6_network`, `ipv_any_network`                        | A network, without host bits             |
| `date`, `time`, `datetime`                                               | ISO 8601 dates and times                 |
| `uuid`, `email_str`, `name_email`                                        | A UUID, an email address, `Name <email>` |
| `any_url`, `any_http_url`, `http_url`                                    | A URL                                    |
| `port`                                                                   | A TCP or UDP port, 0 to 65535            |
| `positive_int`, `negative_int`, `positive_float`, `negative_float`       | A number with a sign                     |
| `non_empty_string`, `alfanum`, `ascii_word`, `printable_ascii`, `base64` | A string of a given form                 |

Define a type of your own with a condition, or with `std::validate_type` and a pydantic type:

```inmanta
typedef vlan_id as int matching self >= 1 and self <= 4094

typedef hostname_label as string matching std::validate_type(
    "pydantic.constr", self, {"pattern": "^[a-z0-9-]{1,63}$", "strict": true}
)
```

## Plugins

The most used plugins, by task. The reference below lists all of them.

| Task                          | Plugins                                                                                  |
| ----------------------------- | ---------------------------------------------------------------------------------------- |
| Render a template or a file   | `template`, `source`, `file`, `list_files`                                               |
| Pass secrets and settings     | `create_environment_reference`, `get_env`, `password`, `generate_password`               |
| Use a value found at deploy   | `create_fact_reference`, `getfact`                                                       |
| Know where the model compiles | `environment`, `environment_name`, `environment_server`                                  |
| Work with IP addresses        | `network_address`, `netmask`, `prefixlen`, `ipindex`, `add_to_ip`, `hostname`            |
| Work with strings and lists   | `format`, `replace`, `split`, `lower`, `upper`, `unique`, `flatten`, `key_sort`, `count` |
| Read and write JSON           | `json_loads`, `json_dumps`                                                               |
| Check the model               | `validate`, `assert`, `is_unknown`, `validate_type`                                      |

### Templates and files

`std::template` renders a Jinja2 template from the `templates` folder of a module, and `std::source` returns a file
from its `files` folder as text. The path starts with the name of the module:

```inmanta
motd = std::template("my_module/motd.j2", hostname="web-1", admin="ops@example.com")
banner = std::source("my_module/banner.txt")
```

Without keyword arguments, a template sees the variables of the place it is called from, such as the attributes of the
entity in an implementation.

### Secrets and settings

A reference is resolved by the agent when it deploys the resource, so a secret never ends up in the compiled model or
in the desired state. Pass a reference to the attribute of a resource:

```inmanta
import std::testing

std::testing::NullResource(
    name="db-password",
    agentname="db",
    value=std::create_environment_reference("DB_PASSWORD"),
)
```

The agent then reads `DB_PASSWORD` from its environment. `std::get_env` reads an environment variable of the compiler
instead, and puts its value in the model. `std::password` reads a password from `passwordfile.txt` in the data
directory of the project, and `std::generate_password` creates one there the first time. Both put the password in the
model. See
[References](https://docs.inmanta.com/inmanta-service-orchestrator/latest/model_developers/references.html).

## Resource sets

A `std::ResourceSet` groups resources that belong together, such as those of one service. A partial compile only
replaces the resource sets it changes, and leaves the other resources as they are. See
[Resource sets](https://docs.inmanta.com/inmanta-service-orchestrator/latest/model_developers/resource_sets.html).

```inmanta
import std::testing

std::ResourceSet(
    name="customer-a",
    resources=[std::testing::NullResource(name="vlan-120", agentname="switch-1")],
)
```

## Hosts

`std::Host` is a server or computer with an IP address and an operating system (`std::OS`). Modules that manage servers
build on it: they attach their resources to a host and use its name as the agent. `std` defines the operating systems
`std::linux`, `std::unix`, `std::windows` and a few more, and `std::familyof` checks whether an OS belongs to a family.

```inmanta
web = std::Host(name="web-1", ip="192.0.2.21", os=std::linux)
```

## Testing

`std::testing::NullResource`, from `import std::testing`, changes nothing: a deploy always succeeds and a dry run
finds no difference. With `fail=true`, every dry run and deploy fails instead. Use it to try out a model, the ordering
of resources or resource sets without touching a device.

## Deprecated

- `std::AgentConfig` no longer configures anything: the orchestrator starts every agent by itself since inmanta-core
  15 (ISO 8), and the model never exports it as a resource.
- The plugins `equals`, `select`, `get_env_int`, `filter`, `dict_get`, `contains` and `invert` are deprecated. The
  reference names what replaces each of them.

## Reference

```{toctree}
:maxdepth: 1
autodoc.rst
CHANGELOG.md
```
