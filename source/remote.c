// SPDX-License-Identifier: GPL-2.0
#include <linux/pagemap.h>
#include <linux/slab.h>
#include <linux/uio.h>
#include "http.h"
#include "vtfs.h"

/* Fixed-width fields, little endian. Directory names follow the header. */
struct node_info {
  __le64 ino, size;
  __le32 mode, links;
};

struct directory_entry {
  __le64 cookie, ino;
  __le32 mode, length;
  char name[NAME_MAX];
};

static const struct inode_operations remote_dir_ops;
static const struct inode_operations remote_file_ops;
static const struct file_operations remote_dir_files;
static const struct file_operations remote_files;

static struct inode *remote_inode(struct super_block *sb, struct node_info *info,
                                  bool creating)
{
  u64 ino = le64_to_cpu(info->ino);
  u64 size = le64_to_cpu(info->size);
  u32 mode = le32_to_cpu(info->mode);
  u32 links = le32_to_cpu(info->links);
  struct inode *inode;

  if (ino < VTFS_ROOT || ino > ULONG_MAX || !links || size > VTFS_LIMIT ||
      (!S_ISREG(mode) && !S_ISDIR(mode)))
    return ERR_PTR(-EPROTO);
  /* Hard links must share the same inode, lock and file size. */
  inode = iget_locked(sb, ino);
  if (!inode)
    return ERR_PTR(-ENOMEM);
  if (!(inode->i_state & I_NEW)) {
    if (creating || ((inode->i_mode ^ mode) & S_IFMT)) {
      iput(inode);
      return ERR_PTR(-EPROTO);
    }
    return inode;
  }

  inode->i_mode = mode & (S_IFMT | 0777);
  set_nlink(inode, links);
  i_size_write(inode, size);
  simple_inode_init_ts(inode);
  inode->i_op = S_ISDIR(mode) ? &remote_dir_ops : &remote_file_ops;
  inode->i_fop = S_ISDIR(mode) ? &remote_dir_files : &remote_files;
  unlock_new_inode(inode);
  return inode;
}

struct inode *vtfs_remote_root(struct super_block *sb)
{
  struct node_info info;
  ssize_t n = vtfs_http_call(sb->s_fs_info, "stat", "&ino=" __stringify(VTFS_ROOT),
                             NULL, 0, &info, sizeof(info));

  if (n < 0)
    return ERR_PTR(n);
  if (n != sizeof(info) || le64_to_cpu(info.ino) != VTFS_ROOT ||
      !S_ISDIR(le32_to_cpu(info.mode)))
    return ERR_PTR(-EPROTO);
  info.mode = cpu_to_le32(S_IFDIR | 0700);
  return remote_inode(sb, &info, true);
}

static int name_call(struct inode *parent, struct dentry *entry, const char *op,
                     const char *extra, struct node_info *info)
{
  char args[2 * NAME_MAX + 96];
  size_t len = entry->d_name.len;
  size_t capacity = info ? sizeof(*info) : 0;
  char *end;
  ssize_t n;

  if (len > NAME_MAX)
    return -ENAMETOOLONG;
  end = args + sprintf(args, "&parent=%lu&name=", parent->i_ino);
  end = bin2hex(end, entry->d_name.name, len);
  strscpy(end, extra, sizeof(args) - (end - args));
  n = vtfs_http_call(parent->i_sb->s_fs_info, op, args, NULL, 0, info, capacity);
  if (n < 0)
    return n;
  return n == capacity ? 0 : -EPROTO;
}

static struct dentry *remote_lookup(struct inode *parent, struct dentry *entry,
                                     unsigned int flags)
{
  struct node_info info;
  int err = name_call(parent, entry, "lookup", "", &info);

  if (err == -ENOENT) {
    d_add(entry, NULL);
    return NULL;
  }
  if (err)
    return ERR_PTR(err);
  if (le64_to_cpu(info.ino) <= VTFS_ROOT)
    return ERR_PTR(-EPROTO);
  return d_splice_alias(remote_inode(parent->i_sb, &info, false), entry);
}

static int remote_iterate(struct file *file, struct dir_context *ctx)
{
  struct inode *dir = file_inode(file);
  struct directory_entry item;
  char args[80];

  if (!dir_emit_dots(file, ctx))
    return 0;
  for (;;) {
    u64 cookie;
    u32 len, mode;
    ssize_t n;

    snprintf(args, sizeof(args), "&parent=%lu&after=%lld", dir->i_ino, ctx->pos - 2);
    n = vtfs_http_call(dir->i_sb->s_fs_info, "list", args, NULL, 0, &item, sizeof(item));
    if (n <= 0)
      return n;
    if (n < offsetof(struct directory_entry, name))
      return -EPROTO;
    cookie = le64_to_cpu(item.cookie);
    len = le32_to_cpu(item.length);
    mode = le32_to_cpu(item.mode);
    if (!len || len > NAME_MAX || n != offsetof(struct directory_entry, name) + len ||
        cookie <= ctx->pos - 2 || cookie > S64_MAX - 2 ||
        memchr(item.name, '/', len) || memchr(item.name, 0, len) ||
        (!S_ISDIR(mode) && !S_ISREG(mode)))
      return -EPROTO;
    if (!dir_emit(ctx, item.name, len, le64_to_cpu(item.ino),
                  S_ISDIR(mode) ? DT_DIR : DT_REG))
      return 0;
    ctx->pos = cookie + 2;
  }
}

static int remote_add(struct inode *dir, struct dentry *entry, umode_t mode)
{
  struct node_info info;
  struct inode *inode;
  char extra[24];
  int err;

  snprintf(extra, sizeof(extra), "&mode=%u", mode & 0777);
  err = name_call(dir, entry, S_ISDIR(mode) ? "mkdir" : "create", extra, &info);
  if (err)
    return err;
  if (le64_to_cpu(info.ino) <= VTFS_ROOT ||
      (le32_to_cpu(info.mode) & S_IFMT) != (mode & S_IFMT))
    return -EPROTO;
  inode = remote_inode(dir->i_sb, &info, true);
  if (IS_ERR(inode))
    return PTR_ERR(inode);
  if (S_ISDIR(mode))
    inc_nlink(dir);
  d_instantiate(entry, inode);
  return 0;
}

static int remote_create(struct mnt_idmap *idmap, struct inode *dir,
                         struct dentry *entry, umode_t mode, bool excl)
{
  return remote_add(dir, entry, S_IFREG | mode);
}

static int remote_mkdir(struct mnt_idmap *idmap, struct inode *dir,
                        struct dentry *entry, umode_t mode)
{
  return remote_add(dir, entry, S_IFDIR | mode);
}

static int remote_link(struct dentry *old, struct inode *dir, struct dentry *entry)
{
  struct inode *inode = d_inode(old);
  struct node_info info;
  char extra[32];
  int err;

  snprintf(extra, sizeof(extra), "&ino=%lu", inode->i_ino);
  err = name_call(dir, entry, "link", extra, &info);
  if (err)
    return err;
  if (le64_to_cpu(info.ino) != inode->i_ino)
    return -EPROTO;
  inc_nlink(inode);
  ihold(inode);
  d_instantiate(entry, inode);
  return 0;
}

static int remote_remove(struct inode *dir, struct dentry *entry)
{
  struct inode *inode = d_inode(entry);
  bool is_dir = S_ISDIR(inode->i_mode);
  int err = name_call(dir, entry, is_dir ? "rmdir" : "unlink", "", NULL);

  if (err)
    return err;
  if (is_dir) {
    drop_nlink(dir);
    clear_nlink(inode);
  } else {
    drop_nlink(inode);
  }
  return 0;
}

static int remote_setattr(struct mnt_idmap *idmap, struct dentry *entry,
                          struct iattr *attr)
{
  struct inode *inode = d_inode(entry);
  char args[80];
  int err = setattr_prepare(idmap, entry, attr);

  if (err)
    return err;
  if (attr->ia_valid & (ATTR_MODE | ATTR_UID | ATTR_GID))
    return -EOPNOTSUPP;
  if (attr->ia_valid & ATTR_SIZE) {
    snprintf(args, sizeof(args), "&ino=%lu&size=%lld", inode->i_ino, attr->ia_size);
    err = vtfs_http_call(inode->i_sb->s_fs_info, "truncate", args, NULL, 0, NULL, 0);
    if (err)
      return err;
    truncate_setsize(inode, attr->ia_size);
  }
  setattr_copy(idmap, inode, attr);
  return 0;
}

static ssize_t remote_read(struct file *file, char __user *dst, size_t count,
                           loff_t *pos)
{
  struct inode *inode = file_inode(file);
  char args[96], *buf;
  ssize_t n;

  if (!count)
    return 0;
  count = min_t(size_t, count, VTFS_HTTP_MAX_PAYLOAD);
  buf = kmalloc(count, GFP_KERNEL);
  if (!buf)
    return -ENOMEM;
  snprintf(args, sizeof(args), "&ino=%lu&offset=%lld&length=%zu",
           inode->i_ino, *pos, count);
  n = vtfs_http_call(inode->i_sb->s_fs_info, "read", args, NULL, 0, buf, count);
  if (n > 0) {
    n -= copy_to_user(dst, buf, n);
    if (n)
      *pos += n;
    else
      n = -EFAULT;
  }
  kfree(buf);
  return n;
}

static ssize_t remote_write_iter(struct kiocb *iocb, struct iov_iter *from)
{
  struct inode *inode = file_inode(iocb->ki_filp);
  char args[80], *buf;
  ssize_t n, done = 0;

  inode_lock(inode);
  n = generic_write_checks(iocb, from);
  if (n <= 0)
    goto unlock;
  buf = kmalloc(VTFS_HTTP_MAX_PAYLOAD, GFP_KERNEL);
  if (!buf) {
    n = -ENOMEM;
    goto unlock;
  }
  while (iov_iter_count(from)) {
    size_t len = min_t(size_t, iov_iter_count(from), VTFS_HTTP_MAX_PAYLOAD);

    if (!copy_from_iter_full(buf, len, from)) {
      n = -EFAULT;
      break;
    }
    snprintf(args, sizeof(args), "&ino=%lu&offset=%lld", inode->i_ino, iocb->ki_pos);
    n = vtfs_http_call(inode->i_sb->s_fs_info, "write", args, buf, len, NULL, 0);
    if (n) {
      iov_iter_revert(from, len);
      break;
    }
    iocb->ki_pos += len;
    done += len;
    if (iocb->ki_pos > i_size_read(inode))
      i_size_write(inode, iocb->ki_pos);
    inode_set_mtime_to_ts(inode, inode_set_ctime_current(inode));
  }
  kfree(buf);
unlock:
  inode_unlock(inode);
  return done ? done : n;
}

static const struct inode_operations remote_dir_ops = {
  .lookup = remote_lookup,
  .create = remote_create,
  .mkdir = remote_mkdir,
  .link = remote_link,
  .unlink = remote_remove,
  .rmdir = remote_remove,
  .setattr = remote_setattr,
};

static const struct inode_operations remote_file_ops = {
  .setattr = remote_setattr,
};

static const struct file_operations remote_dir_files = {
  .iterate_shared = remote_iterate,
  .read = generic_read_dir,
  .llseek = generic_file_llseek,
};

static const struct file_operations remote_files = {
  .read = remote_read,
  .write_iter = remote_write_iter,
  .llseek = generic_file_llseek,
  .fsync = noop_fsync,
};
