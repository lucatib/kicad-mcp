"""GPIO-only STM32Cube HAL diagnostics from verified KiCad netlist paths."""
import re

from .errors import ToolInputError


def diagnostics(data, reference, devices, skipped):
    part = next(c["part"] for c in data["components"] if c["reference"] == reference)
    family = re.match(r"STM32(F[0-47]|G[04]|H[57]|L[0145]|U5|WB|WL)", part.upper())
    if not family:
        raise ToolInputError(f"Unsupported STM32Cube HAL family for {part}.")
    header = f"stm32{family[1].lower()}xx_hal.h"
    definitions, init, loop, mapped = [], [], [], []
    names, ports = set(), set()
    for device in devices:
        kind, gpio = device["kind"], device["gpio"]
        if kind not in {"button", "led"}:
            skipped.append(device["net"])
            continue
        name = re.sub("[^A-Z0-9]+", "_", device["net"].upper()).strip("_")
        if not name or name in names:
            raise ToolInputError(f"Missing or ambiguous GPIO alias for {device['net']}.")
        names.add(name)
        ports.add(gpio[1])
        prefix = "PIN_" + name
        pins = f"{prefix}_PORT, {prefix}_MASK"
        definitions.extend([f"#define {prefix}_PORT GPIO{gpio[1]}",
                            f"#define {prefix}_MASK GPIO_PIN_{gpio[2:]}"])
        init.append(f"pin.Pin = {prefix}_MASK;")
        if kind == "led":
            off = "GPIO_PIN_RESET" if device["active_high"] else "GPIO_PIN_SET"
            init += [f"HAL_GPIO_WritePin({pins}, {off});",
                     "pin.Mode = GPIO_MODE_OUTPUT_PP;", "pin.Pull = GPIO_NOPULL;"]
            loop.append(f"HAL_GPIO_TogglePin({pins});")
        else:
            definitions.append(f"volatile unsigned int pressed_{name};")
            init += ["pin.Mode = GPIO_MODE_INPUT;", "pin.Pull = GPIO_PULLUP;"]
            loop.append(f"pressed_{name} = (HAL_GPIO_ReadPin({pins}) == GPIO_PIN_RESET);")
        init.append(f"HAL_GPIO_Init({prefix}_PORT, &pin);")
        mapped.append(device)
    if not mapped:
        raise ToolInputError("No direct STM32 LED/resistor path or grounded pushbutton found.")
    clocks = [f"__HAL_RCC_GPIO{port}_CLK_ENABLE();" for port in sorted(ports)]
    lines = [f'#include "{header}"', "", *definitions, "",
             "int main(void)", "{", "    HAL_Init();", "    GPIO_InitTypeDef pin = {0};",
             "    pin.Speed = GPIO_SPEED_FREQ_LOW;", *("    "+stmt for stmt in clocks+init),
             "    for (;;) {", *("        "+stmt for stmt in loop),
             "        HAL_Delay(500);", "    }", "}", "",
             "void SysTick_Handler(void)", "{", "    HAL_IncTick();", "}"]
    return {"filename": "main.c", "content": "\n".join(lines)+"\n", "devices": mapped,
            "skipped": skipped, "mcu": part, "header": header,
            "review": "Uses reset clocks and owns SysTick. Check the exact Cube HAL target, "
                      "power, LED resistors and polarity before flashing. Watch pressed_* in a debugger."}
