#ifndef VTFS_HTTP_H
#define VTFS_HTTP_H

#include <linux/types.h>

#define VTFS_HTTP_MAX_PAYLOAD 4096

/*
 * Send a POST to the VTFS server. Token and method are URL-safe strings.
 * Args contains the encoded query suffix beginning with '&', or "".
 * Return the number of payload bytes written to out, or a negative errno.
 */
ssize_t vtfs_http_call(const char *token, const char *method, const char *args,
                       const void *body, size_t body_len, void *out, size_t capacity);

#endif /* VTFS_HTTP_H */
