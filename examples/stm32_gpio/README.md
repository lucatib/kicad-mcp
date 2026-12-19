# STM32Cube GPIO round trip

The example uses the KiCad symbol `MCU_ST_STM32F4:STM32F401RETx` and the
PlatformIO Nucleo F401RE target. The test in `tests/test_stm32.py` generates
a temporary sheet, reads its netlist and compares the generated C with
`src/main.c`. Build from the repository root with
`pio run -d examples/stm32_gpio`. No upload is required.

To try the same path via MCP, pass the active definitions from CubeMX
`main.h` and the relevant calls from the C source together as the code
argument to `create_firmware_schematic`. For example:

```c
#define LD2_Pin GPIO_PIN_5
#define LD2_GPIO_Port GPIOA
#define B1_GPIO_Port GPIOC
#define B1_Pin GPIO_PIN_13
HAL_GPIO_TogglePin(LD2_GPIO_Port, LD2_Pin);
HAL_GPIO_ReadPin(B1_GPIO_Port, B1_Pin);
```

The proposed peripheral connections assume an active-high LED with a
series resistor and a grounded button using an internal pull-up. A HAL read
alone cannot establish button polarity. Inspect the proposal and unresolved
signals. The sheet does not reconstruct the complete Nucleo board.

Call `generate_peripheral_firmware` on the saved sheet with target `stm32`.
It recognizes direct LED/resistor paths of either polarity and grounded
buttons. The diagnostic toggles LEDs and updates volatile `pressed_*` variables
every 500 ms. Inspect them in a debugger. The generated main owns SysTick
and uses reset clocks. Do not duplicate the handler in another source file.

Only the F401RE build has been verified here. Check HAL support, pin
multiplexing, actual supply and board circuitry before running on hardware.
ADC, bus and actuator drivers are outside this GPIO example.
