// SPDX-License-Identifier: GPL-2.0
#include <linux/ctype.h>
#include <linux/module.h>
#include <linux/pagemap.h>
#include <linux/slab.h>
#include "vtfs.h"

static const struct inode_operations ram_dir_ops;

static const struct file_operations ram_file_ops = {
  .read_iter = generic_file_read_iter,
  .write_iter = generic_file_write_iter,
  .llseek = generic_file_llseek,
  .fsync = noop_fsync,
};

static struct inode *ram_inode(struct super_block *sb, struct inode *dir,
                               umode_t mode)
{
  struct inode *inode = new_inode(sb);

  if (!inode)
    return ERR_PTR(-ENOMEM);
  inode->i_ino = dir ? iunique(sb, VTFS_ROOT) : VTFS_ROOT;
  inode_init_owner(&nop_mnt_idmap, inode, dir, mode);
  simple_inode_init_ts(inode);
  if (S_ISDIR(mode)) {
    inode->i_op = &ram_dir_ops;
    inode->i_fop = &simple_dir_operations;
    inc_nlink(inode);
  } else {
    inode->i_fop = &ram_file_ops;
    inode->i_mapping->a_ops = &ram_aops;
    mapping_set_unevictable(inode->i_mapping);
  }
  return inode;
}

static int ram_add(struct inode *parent, struct dentry *entry, umode_t mode)
{
  struct inode *inode = ram_inode(parent->i_sb, parent, mode);

  if (IS_ERR(inode))
    return PTR_ERR(inode);
  if (S_ISDIR(mode))
    inc_nlink(parent);
  d_instantiate(entry, inode);
  /* The dcache is our directory storage. simple_unlink drops this pin. */
  dget(entry);
  inode_set_mtime_to_ts(parent, inode_set_ctime_current(parent));
  return 0;
}

static int ram_create(struct mnt_idmap *idmap, struct inode *dir,
                      struct dentry *entry, umode_t mode, bool excl)
{
  return ram_add(dir, entry, S_IFREG | mode);
}

static int ram_mkdir(struct mnt_idmap *idmap, struct inode *dir,
                     struct dentry *entry, umode_t mode)
{
  return ram_add(dir, entry, S_IFDIR | mode);
}

static const struct inode_operations ram_dir_ops = {
  .lookup = simple_lookup,
  .create = ram_create,
  .mkdir = ram_mkdir,
  .link = simple_link,
  .unlink = simple_unlink,
  .rmdir = simple_rmdir,
};

static const struct super_operations vtfs_ops = {
  .statfs = simple_statfs,
  .drop_inode = generic_delete_inode,
};

static int vtfs_fill_super(struct super_block *sb, void *token, int silent)
{
  struct inode *root;

  sb->s_magic = 0x56544653;
  sb->s_op = &vtfs_ops;
  sb->s_maxbytes = VTFS_LIMIT;
  sb->s_blocksize = PAGE_SIZE;
  sb->s_blocksize_bits = PAGE_SHIFT;
  sb->s_time_gran = 1;
  if (token) {
    sb->s_fs_info = kstrdup(token, GFP_KERNEL);
    if (!sb->s_fs_info)
      return -ENOMEM;
    root = vtfs_remote_root(sb);
  } else {
    root = ram_inode(sb, NULL, S_IFDIR | 0700);
  }
  if (IS_ERR(root))
    return PTR_ERR(root);
  sb->s_root = d_make_root(root);
  return sb->s_root ? 0 : -ENOMEM;
}

static struct dentry *vtfs_mount(struct file_system_type *type, int flags,
                                  const char *source, void *data)
{
  const char *p;
  void *token = NULL;

  if (data && *(char *)data) {
    if (strcmp(data, "remote") || !source || !*source || strlen(source) > 64)
      return ERR_PTR(-EINVAL);
    for (p = source; *p; p++)
      if (!isalnum(*p) && *p != '_' && *p != '-')
        return ERR_PTR(-EINVAL);
    token = (void *)source;
  }
  return mount_nodev(type, flags, token, vtfs_fill_super);
}

static void vtfs_kill_sb(struct super_block *sb)
{
  void *token = sb->s_fs_info;

  if (token)
    kill_anon_super(sb);
  else
    kill_litter_super(sb);
  kfree(token);
}

static struct file_system_type vtfs_type = {
  .owner = THIS_MODULE,
  .name = "vtfs",
  .mount = vtfs_mount,
  .kill_sb = vtfs_kill_sb,
};

static int __init vtfs_init(void)
{
  int err = register_filesystem(&vtfs_type);

  if (!err)
    pr_info("[vtfs] VTFS joined the kernel\n");
  return err;
}

static void __exit vtfs_exit(void)
{
  unregister_filesystem(&vtfs_type);
  pr_info("[vtfs] VTFS left the kernel\n");
}

module_init(vtfs_init);
module_exit(vtfs_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("VTFS RAM and HTTP filesystem");
