#include "http.h"

#include <linux/ctype.h>
#include <linux/inet.h>
#include <linux/jiffies.h>
#include <linux/module.h>
#include <linux/sched/mm.h>
#include <linux/slab.h>
#include <net/net_namespace.h>
#include <net/sock.h>

#define VTFS_HTTP_HEADER_LIMIT 2048
#define VTFS_HTTP_TIMEOUT (5 * HZ)

static char *server_ip = "127.0.0.1";
module_param(server_ip, charp, 0444);
MODULE_PARM_DESC(server_ip, "IPv4 address of the VTFS server");

static ushort server_port = 8080;
module_param(server_port, ushort, 0444);
MODULE_PARM_DESC(server_port, "TCP port of the VTFS server");

static long vtfs_http_remaining(unsigned long deadline)
{
  unsigned long now = jiffies;

  return time_before(now, deadline) ? deadline - now : 0;
}

static int vtfs_http_send(struct socket *sock, const char *data, size_t len,
                          unsigned long deadline)
{
  while (len) {
    struct msghdr msg = { .msg_flags = MSG_NOSIGNAL };
    struct kvec vec = { .iov_base = (void *)data, .iov_len = len };
    long timeout = vtfs_http_remaining(deadline);
    int ret;

    if (!timeout)
      return -ETIMEDOUT;
    WRITE_ONCE(sock->sk->sk_sndtimeo, timeout);
    ret = kernel_sendmsg(sock, &msg, &vec, 1, len);
    if (ret <= 0)
      return ret == -EAGAIN ? -ETIMEDOUT : (ret ?: -EPIPE);
    data += ret;
    len -= ret;
  }
  return 0;
}

static int vtfs_http_recv(struct socket *sock, char *data, size_t len,
                          unsigned long deadline)
{
  struct msghdr msg = {};
  struct kvec vec = { .iov_base = data, .iov_len = len };
  long timeout = vtfs_http_remaining(deadline);
  int ret;

  if (!timeout)
    return -ETIMEDOUT;
  WRITE_ONCE(sock->sk->sk_rcvtimeo, timeout);
  ret = kernel_recvmsg(sock, &msg, &vec, 1, len, 0);
  if (ret <= 0)
    return ret == -EAGAIN ? -ETIMEDOUT : (ret ?: -EPROTO);
  return ret;
}

/* The caller terminates the header at its last empty line before parsing. */
static int vtfs_http_content_length(char *header)
{
  char *line_end, *value;
  int length = -1;

  line_end = strstr(header, "\r\n");
  if (!line_end)
    return -EPROTO;
  *line_end = '\0';
  if ((strncmp(header, "HTTP/1.0 200", 12) && strncmp(header, "HTTP/1.1 200", 12)) ||
      (header[12] != '\0' && header[12] != ' '))
    return -EPROTO;
  header = line_end + 2;

  while (*header) {
    line_end = strstr(header, "\r\n");
    if (!line_end)
      return -EPROTO;
    *line_end = '\0';
    value = strchr(header, ':');
    if (!value)
      return -EPROTO;
    *value++ = '\0';
    if (!strcasecmp(header, "Transfer-Encoding"))
      return -EPROTO;
    if (!strcasecmp(header, "Content-Length")) {
      char *end;

      if (length >= 0)
        return -EPROTO;
      value += strspn(value, " \t");
      end = value;
      while (isdigit(*end))
        end++;
      if (end == value || end[strspn(end, " \t")])
        return -EPROTO;
      *end = '\0';
      if (kstrtoint(value, 10, &length))
        return -EPROTO;
    }
    header = line_end + 2;
  }
  return length;
}

static ssize_t vtfs_http_response(struct socket *sock, char *buffer,
                                  void *out, size_t capacity, unsigned long deadline)
{
  size_t used = 0, header_len = 0, i;
  int ret, length;
  __le64 wire_errno;
  u64 error;

  while (used < VTFS_HTTP_HEADER_LIMIT && !header_len) {
    /* The separator may start up to three bytes before this receive. */
    i = used > 3 ? used - 3 : 0;
    ret = vtfs_http_recv(sock, buffer + used, VTFS_HTTP_HEADER_LIMIT - used, deadline);
    if (ret < 0)
      return ret;
    used += ret;
    for (; i + 4 <= used; i++) {
      if (!memcmp(buffer + i, "\r\n\r\n", 4)) {
        header_len = i + 4;
        break;
      }
    }
  }
  if (!header_len || memchr(buffer, '\0', header_len))
    return -EPROTO;

  buffer[header_len - 2] = '\0';
  length = vtfs_http_content_length(buffer);
  if (length < (int)sizeof(wire_errno) ||
      length > sizeof(wire_errno) + VTFS_HTTP_MAX_PAYLOAD ||
      used > header_len + length)
    return -EPROTO;

  while (used < header_len + length) {
    ret = vtfs_http_recv(sock, buffer + used, header_len + length - used, deadline);
    if (ret < 0)
      return ret;
    used += ret;
  }

  memcpy(&wire_errno, buffer + header_len, sizeof(wire_errno));
  error = le64_to_cpu(wire_errno);
  length -= sizeof(wire_errno);
  if (error) {
    if (error > EHWPOISON || length)
      return -EPROTO;
    return -(int)error;
  }
  if (length > capacity)
    return -ENOSPC;
  if (length)
    memcpy(out, buffer + header_len + sizeof(wire_errno), length);
  return length;
}

ssize_t vtfs_http_call(const char *token, const char *method, const char *args,
                       const void *body, size_t body_len, void *out, size_t capacity)
{
  struct sockaddr_in address = { .sin_family = AF_INET, .sin_port = htons(server_port) };
  unsigned long deadline = jiffies + VTFS_HTTP_TIMEOUT;
  const char *address_end;
  struct socket *sock;
  unsigned int nofs_flags;
  char *buffer;
  ssize_t ret;
  int header_len;
  long timeout;

  if (!server_port ||
      !in4_pton(server_ip, -1, (u8 *)&address.sin_addr.s_addr, -1, &address_end) ||
      *address_end)
    return -EINVAL;
  if (body_len > VTFS_HTTP_MAX_PAYLOAD || (body_len && !body) || (capacity && !out))
    return -EINVAL;

  nofs_flags = memalloc_nofs_save();
  buffer = kmalloc(VTFS_HTTP_HEADER_LIMIT + sizeof(__le64) + VTFS_HTTP_MAX_PAYLOAD,
                   GFP_KERNEL);
  if (!buffer) {
    ret = -ENOMEM;
    goto restore_nofs;
  }

  header_len = snprintf(buffer, VTFS_HTTP_HEADER_LIMIT,
                        "POST /api/%s?token=%s%s HTTP/1.0\r\nHost: %s:%hu\r\n"
                        "Content-Type: application/octet-stream\r\n"
                        "Content-Length: %zu\r\nConnection: close\r\n\r\n",
                        method, token, args, server_ip, server_port, body_len);
  if (header_len >= VTFS_HTTP_HEADER_LIMIT) {
    ret = -E2BIG;
    goto free_buffer;
  }

  ret = sock_create_kern(&init_net, AF_INET, SOCK_STREAM, IPPROTO_TCP, &sock);
  if (ret)
    goto free_buffer;

  timeout = vtfs_http_remaining(deadline);
  if (!timeout) {
    ret = -ETIMEDOUT;
    goto release_socket;
  }
  WRITE_ONCE(sock->sk->sk_sndtimeo, timeout);
  ret = kernel_connect(sock, (struct sockaddr *)&address, sizeof(address), 0);
  if (ret) {
    if (ret == -EINPROGRESS)
      ret = -ETIMEDOUT;
    goto release_socket;
  }

  ret = vtfs_http_send(sock, buffer, header_len, deadline);
  if (!ret)
    ret = vtfs_http_send(sock, body, body_len, deadline);
  if (!ret)
    ret = vtfs_http_response(sock, buffer, out, capacity, deadline);

release_socket:
  sock_release(sock);
free_buffer:
  kfree(buffer);
restore_nofs:
  memalloc_nofs_restore(nofs_flags);
  return ret;
}
