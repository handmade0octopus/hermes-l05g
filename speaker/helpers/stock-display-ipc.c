/* Send a stock JSON IPC command to the time_show Unix socket (/tmp/12778).
 *
 * Packet layout:
 *   20 20 01 25 | command (1 byte) | UTF-8 JSON payload (no NUL terminator)
 *
 * Verified commands:
 *   0x2b {"aml_screen_bright":{"screen_brightness":68}}  brightness (JSON number)
 *   0x2d {"aml_screen_switch":{"switch_onoff":"on"}}     presentation on
 */
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static int write_all(int fd, const uint8_t *data, size_t length) {
    while (length) {
        ssize_t done = write(fd, data, length);
        if (done < 0 && errno == EINTR) continue;
        if (done <= 0) return -1;
        data += done;
        length -= (size_t)done;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "Usage: %s COMMAND_HEX JSON_PAYLOAD\n", argv[0]);
        return 2;
    }
    char *end = NULL;
    unsigned long command = strtoul(argv[1], &end, 0);
    if (!end || *end != '\0' || command > 255 || strlen(argv[2]) > 1000) return 2;

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        fprintf(stderr, "socket: %s\n", strerror(errno));
        return 1;
    }
    struct sockaddr_un address;
    memset(&address, 0, sizeof(address));
    address.sun_family = AF_UNIX;
    snprintf(address.sun_path, sizeof(address.sun_path), "%s", "/tmp/12778");
    if (connect(fd, (struct sockaddr *)&address, sizeof(address)) < 0) {
        fprintf(stderr, "connect /tmp/12778: %s\n", strerror(errno));
        close(fd);
        return 1;
    }
    uint8_t packet[1005];
    packet[0] = 0x20;
    packet[1] = 0x20;
    packet[2] = 0x01;
    packet[3] = 0x25;
    packet[4] = (uint8_t)command;
    size_t length = strlen(argv[2]);
    memcpy(packet + 5, argv[2], length);
    if (write_all(fd, packet, length + 5) != 0) {
        fprintf(stderr, "write: %s\n", strerror(errno));
        close(fd);
        return 1;
    }
    printf("stock display IPC command=0x%02lx payload=%s\n", command, argv[2]);
    close(fd);
    return 0;
}
