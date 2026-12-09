"""
Copyright 2026 Inmanta

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

Contact: code@inmanta.com

The json encoding of the installed inmanta-core, for modules that support several core versions. inmanta-core 21 deprecates
its other json encoders in favour of inmanta.util.to_json and to_jsonable, and the patch releases of ISO9 add both. On
ISO8 and on an older ISO9 patch release, the functions below encode the same way.
"""

try:
    from inmanta.util import to_json, to_jsonable
except ImportError:
    # inmanta-core without util.to_json

    def to_json(value: object) -> bytes:
        """
        Encode a value as UTF-8 json, the way the API of inmanta-core does.
        """
        from inmanta.protocol.common import json_encode

        return json_encode(value).encode()

    def to_jsonable(o: object) -> object:
        """
        Convert o into a value json can encode, like to_json does. Use it as a json.dumps default hook.
        """
        from inmanta.protocol.common import custom_json_encoder

        return custom_json_encoder(o)


__all__ = ["to_json", "to_jsonable"]
