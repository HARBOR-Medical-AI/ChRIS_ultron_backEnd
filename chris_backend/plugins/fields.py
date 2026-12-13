from typing import override

from django.db import models
from django.core.exceptions import ValidationError


class MemoryInt(int):
    def __new__(cls, memory_str, *args, **kwargs):
        """Convert memory_str in format "xMi" or "xGi" to an integer in MiB.

        Throws ValueError if the input string is not formatted correctly. Examples::

            MemoryInt("128Mi") -> 128
            MemoryInt("1Gi")   -> 1024
        """
        if isinstance(memory_str, int):
            return super(MemoryInt, cls).__new__(cls, memory_str)
        try:
            suffix = memory_str[-2:]
            if suffix == "Gi":
                memory_int = int(memory_str[:-2]) * 1024
            elif suffix == "Mi":
                memory_int = int(memory_str[:-2])
            else:
                raise ValueError
            if memory_int <= 0:
                raise ValueError
        except (IndexError, ValueError):
            raise ValueError(
                "Memory format incorrect. Format is xMi or xGi where x is an integer."
            )
        return super(MemoryInt, cls).__new__(cls, memory_int)


class CPUInt(int):
    def __new__(cls, cpu_str, *args, **kwargs):
        """Convert cpu_str in format "xm" to an integer in millicores.

        Throws ValueError if the input string is not formatted correctly. Example::

            CPUInt("2000m") -> 2000
        """
        if isinstance(cpu_str, int):
            return super(CPUInt, cls).__new__(cls, cpu_str)
        try:
            cpu_int = int(cpu_str[:-1])
            if cpu_str[-1] != "m" or cpu_int <= 0:
                raise ValueError
        except (IndexError, ValueError):
            raise ValueError(
                "CPU format incorrect. Format is xm where x is an integer in millicores."
            )
        return super(CPUInt, cls).__new__(cls, cpu_int)


class MemoryField(models.Field):
    """Stores memory quantity as integer."""

    error_message = (
        "Memory format incorrect. Format is xMi or xGi where x is an integer."
    )

    @override
    def get_internal_type(self):
        return "IntegerField"

    @override
    def get_prep_value(self, value):
        """Python object --> Query Value."""
        if value is None:
            return None
        return int(value)

    @override
    def to_python(self, value):
        """Query value --> Python object."""
        if value is None:
            return None
        try:
            return MemoryInt(value)
        except ValueError:
            raise ValidationError(self.error_message)


class CPUField(models.Field):
    """Stores CPU quantity as integer in millicores."""

    error_message = (
        "CPU format incorrect. Format is xm where x is an integer in millicores."
    )

    @override
    def get_internal_type(self):
        return "IntegerField"

    @override
    def get_prep_value(self, value):
        """Python object --> Query Value."""
        if value is None:
            return None
        return int(value)

    @override
    def to_python(self, value):
        """Query value --> Python object."""
        if value is None:
            return None
        try:
            return CPUInt(value)
        except ValueError:
            raise ValidationError(self.error_message)
