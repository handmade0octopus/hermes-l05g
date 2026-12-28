/* Direct IS31FL3236 segment/PWM writer over I2C (/dev/i2c-1, address 0x3c).
 *
 * Supports right-aligned text of up to four glyphs or raw segment bitmasks via
 * @m0,m1,m2,m3 (bit 0 = segment a, ..., bit 6 = segment g). Clears all 36 PWM
 * channels (segments, decimal points, colon and icon channels) before applying
 * the requested masks, then latches via register 0x25. Never uses reset 0x4f.
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/i2c.h>
#include <linux/i2c-dev.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

/* From the device tree (outN labels 0_a..3_g, left to right): segment order a b c d e f g. */
static const uint8_t digit_channels[4][7] = {
    {24, 27, 28, 26, 22, 23, 25},
    {33, 35, 34, 31, 29, 30, 32},
    {4, 8, 7, 6, 2, 3, 5},
    {11, 15, 14, 13, 10, 9, 12},
};

static int write_register(int fd, uint8_t reg, uint8_t value) {
    union i2c_smbus_data data;
    struct i2c_smbus_ioctl_data args;
    memset(&data, 0, sizeof(data));
    memset(&args, 0, sizeof(args));
    data.byte = value;
    args.read_write = I2C_SMBUS_WRITE;
    args.command = reg;
    args.size = I2C_SMBUS_BYTE_DATA;
    args.data = &data;
    return ioctl(fd, I2C_SMBUS, &args);
}

static int glyph(char character) {
    switch (character) {
        case ' ': return 0x00;
        case '-': return 0x40;
        case '_': return 0x08;
        case '0': return 0x3f;
        case '1': return 0x06;
        case '2': return 0x5b;
        case '3': return 0x4f;
        case '4': return 0x66;
        case '5': case 'S': return 0x6d;
        case '6': return 0x7d;
        case '7': return 0x07;
        case '8': return 0x7f;
        case '9': return 0x6f;
        case 'A': case 'a': return 0x77;
        case 'B': case 'b': return 0x7c;
        case 'C': return 0x39;
        case 'c': return 0x58;
        case 'D': case 'd': return 0x5e;
        case 'E': case 'e': return 0x79;
        case 'F': case 'f': return 0x71;
        case 'G': case 'g': return 0x6f;
        case 'H': return 0x76;
        case 'h': return 0x74;
        case 'I': case 'i': return 0x06;
        case 'J': case 'j': return 0x1e;
        case 'L': case 'l': return 0x38;
        case 'N': case 'n': return 0x54;
        case 'O': return 0x3f;
        case 'o': return 0x5c;
        case 'P': case 'p': return 0x73;
        case 'r': return 0x50;
        case 'T': case 't': return 0x78;
        case 'U': return 0x3e;
        case 'u': return 0x1c;
        case 'Y': case 'y': return 0x6e;
        default: return -1;
    }
}

static int parse_masks(const char *input, uint8_t masks[4]) {
    if (input[0] == '@') {
        char *copy = strdup(input + 1);
        if (!copy) return -1;
        char *save = NULL;
        for (int index = 0; index < 4; ++index) {
            char *token = strtok_r(index == 0 ? copy : NULL, ",", &save);
            if (!token || token[0] == '\0') { free(copy); return -1; }
            char *end = NULL;
            unsigned long value = strtoul(token, &end, 0);
            if (!end || *end != '\0' || value > 255) { free(copy); return -1; }
            masks[index] = (uint8_t)value;
        }
        if (strtok_r(NULL, ",", &save)) { free(copy); return -1; }
        free(copy);
        return 0;
    }
    size_t length = strlen(input);
    if (length > 4) return -1;
    char padded[5] = {' ', ' ', ' ', ' ', 0};
    memcpy(padded + 4 - length, input, length);
    for (int index = 0; index < 4; ++index) {
        int value = glyph(padded[index]);
        if (value < 0) return -1;
        masks[index] = (uint8_t)value;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2 || argc > 3) {
        fprintf(stderr, "Usage: %s TEXT|@MASK0,MASK1,MASK2,MASK3 [BRIGHTNESS]\n", argv[0]);
        return 2;
    }
    char *end = NULL;
    unsigned long brightness = 68;
    if (argc == 3) {
        brightness = strtoul(argv[2], &end, 0);
        if (!end || *end != '\0' || brightness > 255) return 2;
    }
    uint8_t masks[4];
    if (parse_masks(argv[1], masks)) {
        fprintf(stderr, "Unsupported text or masks; use at most four ASCII glyphs\n");
        return 2;
    }
    const char *i2c_dev = getenv("HERMES_DISPLAY_I2C_DEV");
    if (!i2c_dev || !i2c_dev[0]) i2c_dev = "/dev/i2c-1";
    int fd = open(i2c_dev, O_RDWR);
    if (fd < 0) {
        fprintf(stderr, "open %s: %s\n", i2c_dev, strerror(errno));
        return 1;
    }
    if (ioctl(fd, I2C_SLAVE_FORCE, 0x3c) < 0) {
        fprintf(stderr, "I2C_SLAVE_FORCE: %s\n", strerror(errno));
        close(fd);
        return 1;
    }
    /* Normal operating state using the public Amlogic init sequence.
       PWM registers are latched only by the final 0x25 update. */
    if (write_register(fd, 0x00, 1) < 0) goto write_error;
    for (uint8_t reg = 0x26; reg < 0x4a; ++reg) {
        if (write_register(fd, reg, 1) < 0) goto write_error;
    }
    if (write_register(fd, 0x4a, 0) < 0) goto write_error;
    if (write_register(fd, 0x4b, 1) < 0) goto write_error;
    /* Clear all 36 PWM channels, including colon/icons and decimal points. */
    for (uint8_t channel = 1; channel <= 36; ++channel) {
        if (write_register(fd, channel, 0) < 0) goto write_error;
    }
    for (int position = 0; position < 4; ++position) {
        for (int segment = 0; segment < 7; ++segment) {
            if (!(masks[position] & (1 << segment))) continue;
            uint8_t channel = digit_channels[position][segment];
            if (write_register(fd, channel, (uint8_t)brightness) < 0) goto write_error;
        }
    }
    if (write_register(fd, 0x25, 0) < 0) goto write_error;
    close(fd);
    printf("segments %02x %02x %02x %02x brightness=%lu\n",
           masks[0], masks[1], masks[2], masks[3], brightness);
    return 0;

write_error:
    fprintf(stderr, "I2C write: %s\n", strerror(errno));
    close(fd);
    return 1;
}
