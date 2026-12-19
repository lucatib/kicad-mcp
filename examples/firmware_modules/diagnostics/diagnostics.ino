#include <Arduino.h>
#include <Wire.h>

#define PIN_SCL 9
#define PIN_SDA 8
#define PIN_SCK 12
#define PIN_MISO 13
#define PIN_MOSI 11
#define PIN_CS 10
#define PIN_RX 16
#define PIN_TX 17
#define PIN_RELAY 4
#define PIN_SERVO 7
#define PIN_MOTOR_IN1 5
#define PIN_MOTOR_IN2 6
#include <driver/gpio.h>
constexpr bool RELAY_ACTIVE_LOW = true;
void setRelay(bool on) { digitalWrite(PIN_RELAY, on != RELAY_ACTIVE_LOW); }
void setMotor(int direction) {
  digitalWrite(PIN_MOTOR_IN1, LOW);
  digitalWrite(PIN_MOTOR_IN2, LOW);
  delay(10);
  if (direction == 1) digitalWrite(PIN_MOTOR_IN1, HIGH);
  if (direction == -1) digitalWrite(PIN_MOTOR_IN2, HIGH);
}
#include <ESP32Servo.h>
Servo servo;
void setServo(int angle) {
  if (angle < 0 || angle > 180) return;
  if (!servo.attached()) servo.attach(PIN_SERVO, 1000, 2000);
  servo.write(angle);
}
#include <SPI.h>
void spiTransfer(uint8_t *data, size_t count) {
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  digitalWrite(PIN_CS, LOW);
  for (size_t i = 0; i < count; ++i) data[i] = SPI.transfer(data[i]);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}
void uartSend(const uint8_t *data, size_t n) { Serial1.write(data, n); }
#include <Adafruit_SSD1306.h>
Adafruit_SSD1306 display(128, 64, &Wire, -1);
bool oledReady;
void showText(const char *text) {
  if (!oledReady) return;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 0);
  display.print(text);
  display.display();
}
#include <Adafruit_SHT31.h>
Adafruit_SHT31 sht;
bool shtReady;
#include <BH1750.h>
BH1750 lux;
bool luxReady;

void setup() {
  Serial.begin(115200);
  gpio_set_level((gpio_num_t)PIN_RELAY, RELAY_ACTIVE_LOW);
  pinMode(PIN_RELAY, OUTPUT);
  setRelay(false);
  pinMode(PIN_MOTOR_IN1, OUTPUT);
  pinMode(PIN_MOTOR_IN2, OUTPUT);
  setMotor(0);
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_CS);
  Serial1.begin(9600, SERIAL_8N1, PIN_RX, PIN_TX);
  if (Wire.begin(PIN_SDA, PIN_SCL)) {
    for (int addr = 8; addr < 120; ++addr) {
      Wire.beginTransmission(addr);
      if (Wire.endTransmission() == 0) Serial.println(addr, HEX);
    }
  }
  else Serial.println("I2C init failed");
  oledReady = display.begin(SSD1306_SWITCHCAPVCC, 0x3d, true, false);
  showText("Ready");
  shtReady = sht.begin(0x45);
  luxReady = lux.begin(BH1750::CONTINUOUS_HIGH_RES_MODE, 0x23, &Wire);
}

void loop() {
  static bool state = false;
  state = !state;
  while (Serial1.available()) Serial.write(Serial1.read());
  if (shtReady) Serial.printf("SHT31 %.2f C %.2f %%\n", sht.readTemperature(), sht.readHumidity());
  if (luxReady && lux.measurementReady()) Serial.printf("BH1750 %.2f lx\n", lux.readLightLevel());
  delay(500);
}
