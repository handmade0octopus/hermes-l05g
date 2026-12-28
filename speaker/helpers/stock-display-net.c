/* Send a stock network-status packet to the time_show Unix socket (/tmp/12778).
 *
 * Packet layout (13 bytes):
 *   20 20 01 25 25 | status (uint32 big-endian) | auxiliary (uint32 big-endian)
 *
 * Verified state transitions on L05G:
 *   "1 0"       pause stock clock updates (Hermes takes over digits/segments)
 *   "2 0" then "3 0" then "6 0" (about 1 s apart) unlock stock clock display.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "Usage: %s STATUS AUXILIARY\n", argv[0]);
        return 2;
    }
    char *end1 = NULL;
    char *end2 = NULL;
    unsigned long status_arg = strtoul(argv[1], &end1, 0);
    unsigned long aux_arg = strtoul(argv[2], &end2, 0);
    if (!end1 || *end1 != '\0' || !end2 || *end2 != '\0') return 2;

    uint32_t status = htonl((uint32_t)status_arg);
    uint32_t auxiliary = htonl((uint32_t)aux_arg);
    uint8_t packet[13] = {0x20, 0x20, 0x01, 0x25, 0x25};
    memcpy(packet + 5, &status, 4);
    memcpy(packet + 9, &auxiliary, 4);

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
    ssize_t done = write(fd, packet, sizeof(packet));
    if (done != (ssize_t)sizeof(packet)) {
        fprintf(stderr, "write: %s\n", strerror(errno));
        close(fd);
        return 1;
    }
    printf("stock network status=%lu auxiliary=%lu\n", status_arg, aux_arg);
    close(fd);
    return 0;
}
