#define _GNU_SOURCE
#include "mini2_led.h"

#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int yse_playback_value(const char *line) {
    const char *mark;
    int value;
    mark = strstr(line, "Playback ");
    if (!mark || !strchr(line, '[')) {
        return -1;
    }
    value = atoi(mark + 9);
    if (value < 0 || value > 255) {
        return -1;
    }
    return value;
}

int yse_glow_busy(void) {
    FILE *fp;
    int pid = 0;
    fp = fopen("/data/opt/yandex-station/glow.pid", "r");
    if (!fp) {
        return 0;
    }
    if (fscanf(fp, "%d", &pid) != 1) {
        fclose(fp);
        return 0;
    }
    fclose(fp);
    if (pid <= 1) {
        return 0;
    }
    return kill(pid, 0) == 0;
}

int mini2_present(void) {
    return access("/sys/class/leds/mini2:red:ring1/brightness", W_OK) == 0;
}

static int ring_fd[18];
static int ring_ready;

static void ring_open(void) {
    static const char *color[] = {"red", "green", "blue"};
    int i;
    int color_i;
    char path[80];
    if (ring_ready) {
        return;
    }
    for (i = 0; i < 18; i++) {
        ring_fd[i] = -1;
    }
    for (color_i = 0; color_i < 3; color_i++) {
        for (i = 1; i <= 6; i++) {
            int slot = color_i * 6 + (i - 1);
            snprintf(path, sizeof path, "/sys/class/leds/mini2:%s:ring%d/brightness", color[color_i], i);
            ring_fd[slot] = open(path, O_WRONLY | O_CLOEXEC);
        }
    }
    ring_ready = 1;
}

static void ring_write(int slot, int value) {
    char buf[8];
    int n;
    if (slot < 0 || slot >= 18 || ring_fd[slot] < 0) {
        return;
    }
    if (value < 0) {
        value = 0;
    }
    if (value > 255) {
        value = 255;
    }
    n = snprintf(buf, sizeof buf, "%d\n", value);
    if (lseek(ring_fd[slot], 0, SEEK_SET) < 0) {
        return;
    }
    if (write(ring_fd[slot], buf, (size_t)n) != n) {
        return;
    }
}

void mini2_show(int red, int green, int blue) {
    int i;
    int color[3];
    if (red < 0) {
        red = 0;
    }
    if (green < 0) {
        green = 0;
    }
    if (blue < 0) {
        blue = 0;
    }
    if (red > 255) {
        red = 255;
    }
    if (green > 255) {
        green = 255;
    }
    if (blue > 255) {
        blue = 255;
    }
    color[0] = red;
    color[1] = green;
    color[2] = blue;
    ring_open();
    for (i = 0; i < 18; i++) {
        ring_write(i, color[i / 6]);
    }
}

static int clock_fd[34];
static int clock_ready;
static int clock_last[34];
static int clock_got;

static void clock_open(void) {
    static const char *seg[] = {"A", "B", "C", "D", "E", "F", "G"};
    static const char *extra[] = {"PLUS1", "PLUS2", "PLUS3", "PLUS4", "MINUS", "DEGREE"};
    int digit;
    int bit;
    int i;
    char path[80];
    if (clock_ready) {
        return;
    }
    for (i = 0; i < 34; i++) {
        clock_fd[i] = -1;
    }
    for (digit = 1; digit <= 4; digit++) {
        for (bit = 0; bit < 7; bit++) {
            snprintf(path, sizeof path, "/sys/class/leds/mini2:white:clock%s%d/brightness", seg[bit], digit);
            clock_fd[(digit - 1) * 7 + bit] = open(path, O_WRONLY | O_CLOEXEC);
        }
    }
    for (i = 0; i < 6; i++) {
        snprintf(path, sizeof path, "/sys/class/leds/mini2:white:clock%s/brightness", extra[i]);
        clock_fd[28 + i] = open(path, O_WRONLY | O_CLOEXEC);
    }
    clock_ready = 1;
}

static void clock_write(int slot, int value) {
    char buf[8];
    int n;
    if (slot < 0 || slot >= 34 || clock_fd[slot] < 0) {
        return;
    }
    if (value < 0) {
        value = 0;
    }
    if (value > 170) {
        value = 170;
    }
    n = snprintf(buf, sizeof buf, "%d\n", value);
    if (lseek(clock_fd[slot], 0, SEEK_SET) < 0) {
        return;
    }
    if (write(clock_fd[slot], buf, (size_t)n) != n) {
        return;
    }
}

/* Повтор той же яркости драйвер моргает. Сначала зажигаем новое, потом гасим старое,
   чтобы цифра не проходила через пустоту в минуту смены. */
static void clock_put(int slot, int value) {
    if (slot < 0 || slot >= 34) {
        return;
    }
    if (value < 0) {
        value = 0;
    }
    if (value > 170) {
        value = 170;
    }
    if (clock_got && clock_last[slot] == value) {
        return;
    }
    clock_write(slot, value);
    clock_last[slot] = value;
}

static void clock_show(const int want[34]) {
    int i;
    for (i = 0; i < 34; i++) {
        if (!clock_got || want[i] > clock_last[i]) {
            clock_put(i, want[i]);
        }
    }
    for (i = 0; i < 34; i++) {
        clock_put(i, want[i]);
    }
    clock_got = 1;
}

void mini2_digits(int left, int right, int colon, int bright) {
    static const unsigned char mask[10] = {
        0x3f, 0x06, 0x5b, 0x4f, 0x66, 0x6d, 0x7d, 0x07, 0x7f, 0x6f
    };
    int digits[4];
    int want[34];
    int i;
    int bit;
    if (bright < 0) {
        bright = 0;
    }
    if (bright > 170) {
        bright = 170;
    }
    if (left < 0 || left > 99 || right < 0 || right > 99) {
        digits[0] = digits[1] = digits[2] = digits[3] = -1;
    } else {
        digits[0] = left >= 10 ? left / 10 : -1;
        digits[1] = left % 10;
        digits[2] = right / 10;
        digits[3] = right % 10;
    }
    memset(want, 0, sizeof want);
    clock_open();
    for (i = 0; i < 4; i++) {
        unsigned char bits = digits[i] < 0 ? 0 : mask[digits[i]];
        for (bit = 0; bit < 7; bit++) {
            want[i * 7 + bit] = (bits & (1u << bit)) ? bright : 0;
        }
    }
    want[28] = colon ? bright : 0;
    want[29] = colon ? bright : 0;
    clock_show(want);
}

void mini2_clock(int hour, int minute, int colon, int bright) {
    static const unsigned char mask[10] = {
        0x3f, 0x06, 0x5b, 0x4f, 0x66, 0x6d, 0x7d, 0x07, 0x7f, 0x6f
    };
    int digits[4];
    int want[34];
    int i;
    int bit;
    if (bright < 0) {
        bright = 0;
    }
    if (bright > 170) {
        bright = 170;
    }
    if (hour < 0 || hour > 23 || minute < 0 || minute > 59) {
        digits[0] = digits[1] = digits[2] = digits[3] = -1;
    } else {
        digits[0] = hour / 10;
        digits[1] = hour % 10;
        digits[2] = minute / 10;
        digits[3] = minute % 10;
    }
    memset(want, 0, sizeof want);
    clock_open();
    for (i = 0; i < 4; i++) {
        unsigned char bits = digits[i] < 0 ? 0 : mask[digits[i]];
        for (bit = 0; bit < 7; bit++) {
            want[i * 7 + bit] = (bits & (1u << bit)) ? bright : 0;
        }
    }
    want[28] = colon ? bright : 0;
    want[29] = colon ? bright : 0;
    clock_show(want);
}

/* Температура: « 23°», «-5°», «-12°». Градус — верхний квадрат четвёртой цифры. */
void mini2_temp(int value, int bright) {
    static const unsigned char mask[10] = {
        0x3f, 0x06, 0x5b, 0x4f, 0x66, 0x6d, 0x7d, 0x07, 0x7f, 0x6f
    };
    unsigned char cells[4] = {0, 0, 0, 0x63};
    int want[34];
    int mag = value < 0 ? -value : value;
    int i;
    int bit;
    if (bright < 0) {
        bright = 0;
    }
    if (bright > 170) {
        bright = 170;
    }
    if (mag > 99) {
        mag = 99;
    }
    cells[2] = mask[mag % 10];
    if (mag >= 10) {
        cells[1] = mask[mag / 10];
        if (value < 0) {
            cells[0] = 0x40;
        }
    } else if (value < 0) {
        cells[1] = 0x40;
    }
    memset(want, 0, sizeof want);
    clock_open();
    for (i = 0; i < 4; i++) {
        for (bit = 0; bit < 7; bit++) {
            want[i * 7 + bit] = (cells[i] & (1u << bit)) ? bright : 0;
        }
    }
    clock_show(want);
}

/* Радионяня: средняя черта на всех цифрах и двоеточие, чтобы часы не выглядели как время. */
void mini2_listen_mark(int bright) {
    int want[34];
    int i;
    if (bright < 0) {
        bright = 0;
    }
    if (bright > 170) {
        bright = 170;
    }
    memset(want, 0, sizeof want);
    clock_open();
    for (i = 0; i < 4; i++) {
        want[i * 7 + 6] = bright;
    }
    want[28] = bright;
    want[29] = bright;
    clock_show(want);
}
