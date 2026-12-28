/* Read-only diagnostic dump of IS31FL3236 registers 0x00..0x4f on /dev/i2c-1 (0x3c).
 * Requires no unbind of kernel drivers. Never writes to the chip.
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/i2c.h>
#include <linux/i2c-dev.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

static int read_register(int fd, uint8_t reg, uint8_t *value) {
    union i2c_smbus_data data;
    struct i2c_smbus_ioctl_data args;
    memset(&data, 0, sizeof(data));
    memset(&args, 0, sizeof(args));
    args.read_write = I2C_SMBUS_READ;
    args.command = reg;
    args.size = I2C_SMBUS_BYTE_DATA;
    args.data = &data;
    if (ioctl(fd, I2C_SMBUS, &args) < 0) return -1;
    *value = data.byte & 0xff;
    return 0;
}

int main(void) {
    int fd = open("/dev/i2c-1", O_RDWR);
    if (fd < 0) {
        fprintf(stderr, "open /dev/i2c-1: %s\n", strerror(errno));
        return 1;
    }
    if (ioctl(fd, I2C_SLAVE_FORCE, 0x3c) < 0) {
        fprintf(stderr, "I2C_SLAVE_FORCE: %s\n", strerror(errno));
        close(fd);
        return 1;
    }
    for (unsigned int reg = 0; reg <= 0x4f; ++reg) {
        uint8_t value;
        if (read_register(fd, (uint8_t)reg, &value) < 0) {
            fprintf(stderr, "read 0x%02x: %s\n", reg, strerror(errno));
            close(fd);
            return 1;
        }
        printf("%02x %02x\n", reg, value);
    }
    close(fd);
    return 0;
}
