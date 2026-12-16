#ifndef VTFS_H
#define VTFS_H

#include <linux/fs.h>

#define VTFS_ROOT 1000
#define VTFS_LIMIT (1 << 20)

struct inode *vtfs_remote_root(struct super_block *sb);

#endif
