#include "stm32f4xx_hal.h"

#define PIN_B1_PORT GPIOC
#define PIN_B1_MASK GPIO_PIN_13
volatile unsigned int pressed_B1;
#define PIN_LD2_PORT GPIOA
#define PIN_LD2_MASK GPIO_PIN_5

int main(void)
{
    HAL_Init();
    GPIO_InitTypeDef pin = {0};
    pin.Speed = GPIO_SPEED_FREQ_LOW;
    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_GPIOC_CLK_ENABLE();
    pin.Pin = PIN_B1_MASK;
    pin.Mode = GPIO_MODE_INPUT;
    pin.Pull = GPIO_PULLUP;
    HAL_GPIO_Init(PIN_B1_PORT, &pin);
    pin.Pin = PIN_LD2_MASK;
    HAL_GPIO_WritePin(PIN_LD2_PORT, PIN_LD2_MASK, GPIO_PIN_RESET);
    pin.Mode = GPIO_MODE_OUTPUT_PP;
    pin.Pull = GPIO_NOPULL;
    HAL_GPIO_Init(PIN_LD2_PORT, &pin);
    for (;;) {
        pressed_B1 = (HAL_GPIO_ReadPin(PIN_B1_PORT, PIN_B1_MASK) == GPIO_PIN_RESET);
        HAL_GPIO_TogglePin(PIN_LD2_PORT, PIN_LD2_MASK);
        HAL_Delay(500);
    }
}

void SysTick_Handler(void)
{
    HAL_IncTick();
}
