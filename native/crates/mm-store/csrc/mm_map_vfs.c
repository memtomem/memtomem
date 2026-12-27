/*
** A VFS over the default one that keeps a database file mapped for as long as it is open.
**
** With mmap_size set, SQLite unmaps the file whenever another process has committed, because a
** size that changed under a mapping is unspecified by POSIX. A process that stays would then
** fault every page in again for each search. The systems this is built for (macOS and Linux)
** specify it: a shared mapping always shows the file, also after the file was cut and grew
** again, and only an access past the end of the file fails. So the mapping stays, and its usable
** part is measured again where SQLite would have unmapped it. All connections of the process
** share one mapping of a file.
**
** Only reads change. Locks, writes and the shared memory of the log go to the default VFS.
*/
#include <fcntl.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include "sqlite3.h"

#define MM_VFS_NAME "mm-mapped"
/* SQLite may read a little past a page of a damaged database (unixFetch). */
#define MM_EOF_BUFFER 256

typedef struct Mapping Mapping;
struct Mapping {
  dev_t dev;
  ino_t ino;
  /* Never closed: that would drop every lock the process has on the file. */
  int fd;
  char *base;
  sqlite3_int64 size;
  int users;
  Mapping *next;
};

static pthread_mutex_t mappings_lock = PTHREAD_MUTEX_INITIALIZER;
static Mapping *mappings;

typedef struct File File;
struct File {
  sqlite3_file base;
  Mapping *map;
  /* Bytes of the mapping that are inside the file. */
  sqlite3_int64 usable;
  int measured;
  const char *path;
  sqlite3_file *real;
};

static void leave(Mapping *map) {
  if (!map) return;
  pthread_mutex_lock(&mappings_lock);
  if (--map->users == 0) {
    munmap(map->base, (size_t)map->size);
    map->base = 0;
  }
  pthread_mutex_unlock(&mappings_lock);
}

/* A mapping of at least `size` bytes of the file at `path`, or null. */
static Mapping *enter(const char *path, sqlite3_int64 size) {
  struct stat st;
  if (stat(path, &st) != 0 || !S_ISREG(st.st_mode)) return 0;
  pthread_mutex_lock(&mappings_lock);
  Mapping *idle = 0, *found = 0;
  for (Mapping *m = mappings; m && !found; m = m->next) {
    if (m->dev != st.st_dev || m->ino != st.st_ino) continue;
    if (!m->base) idle = m;
    else if (m->size >= size) found = m;
  }
  if (!found) {
    /* Room to grow, so that a store that is written to is not mapped again and again. */
    sqlite3_int64 room = size + size / 2 + (64 << 20);
    int fd = idle ? idle->fd : open(path, O_RDONLY | O_CLOEXEC);
    struct stat own;
    char *base = MAP_FAILED;
    if (fd >= 0 && fstat(fd, &own) == 0 && own.st_dev == st.st_dev && own.st_ino == st.st_ino) {
      base = mmap(0, (size_t)room, PROT_READ, MAP_SHARED, fd, 0);
    }
    if (base != MAP_FAILED && (found = idle ? idle : calloc(1, sizeof(Mapping)))) {
      if (!idle) {
        found->next = mappings;
        mappings = found;
      }
      found->dev = st.st_dev;
      found->ino = st.st_ino;
      found->fd = fd;
      found->base = base;
      found->size = room;
      found->users = 0;
    }
  }
  if (found) found->users++;
  pthread_mutex_unlock(&mappings_lock);
  return found;
}

/* Whether `amount` bytes at `offset` can be read from the mapping. */
static int mapped(File *f, sqlite3_int64 offset, sqlite3_int64 amount) {
  if (!f->measured) {
    sqlite3_int64 size = 0;
    f->measured = 1;
    f->usable = 0;
    if (f->real->pMethods->xFileSize(f->real, &size) != SQLITE_OK || size <= 0) return 0;
    if (!f->map || f->map->size < size) {
      leave(f->map);
      f->map = enter(f->path, size);
    }
    if (f->map) f->usable = size;
  }
  return offset >= 0 && offset + amount <= f->usable;
}

static int map_close(sqlite3_file *file) {
  File *f = (File *)file;
  leave(f->map);
  f->map = 0;
  return f->real->pMethods->xClose(f->real);
}

static int map_read(sqlite3_file *file, void *to, int n, sqlite3_int64 at) {
  File *f = (File *)file;
  if (mapped(f, at, n)) {
    memcpy(to, f->map->base + at, (size_t)n);
    return SQLITE_OK;
  }
  return f->real->pMethods->xRead(f->real, to, n, at);
}

static int map_fetch(sqlite3_file *file, sqlite3_int64 at, int n, void **page) {
  File *f = (File *)file;
  *page = mapped(f, at, (sqlite3_int64)n + MM_EOF_BUFFER) ? f->map->base + at : 0;
  return SQLITE_OK;
}

static int map_unfetch(sqlite3_file *file, sqlite3_int64 at, void *page) {
  (void)at;
  if (!page) ((File *)file)->measured = 0;
  return SQLITE_OK;
}

static int map_control(sqlite3_file *file, int op, void *arg) {
  File *f = (File *)file;
  /* The file below must not make a mapping of its own. */
  if (op == SQLITE_FCNTL_MMAP_SIZE) return SQLITE_OK;
  return f->real->pMethods->xFileControl(f->real, op, arg);
}

#define REAL(file) (((File *)(file))->real)
static int map_write(sqlite3_file *f, const void *p, int n, sqlite3_int64 at) {
  return REAL(f)->pMethods->xWrite(REAL(f), p, n, at);
}
static int map_truncate(sqlite3_file *f, sqlite3_int64 n) {
  ((File *)f)->measured = 0;
  return REAL(f)->pMethods->xTruncate(REAL(f), n);
}
static int map_sync(sqlite3_file *f, int flags) {
  return REAL(f)->pMethods->xSync(REAL(f), flags);
}
static int map_size(sqlite3_file *f, sqlite3_int64 *n) {
  return REAL(f)->pMethods->xFileSize(REAL(f), n);
}
static int map_lock(sqlite3_file *f, int kind) { return REAL(f)->pMethods->xLock(REAL(f), kind); }
static int map_unlock(sqlite3_file *f, int kind) {
  return REAL(f)->pMethods->xUnlock(REAL(f), kind);
}
static int map_reserved(sqlite3_file *f, int *out) {
  return REAL(f)->pMethods->xCheckReservedLock(REAL(f), out);
}
static int map_sector(sqlite3_file *f) { return REAL(f)->pMethods->xSectorSize(REAL(f)); }
static int map_device(sqlite3_file *f) {
  return REAL(f)->pMethods->xDeviceCharacteristics(REAL(f));
}
static int map_shm_map(sqlite3_file *f, int page, int size, int extend, void volatile **out) {
  return REAL(f)->pMethods->xShmMap(REAL(f), page, size, extend, out);
}
static int map_shm_lock(sqlite3_file *f, int offset, int n, int flags) {
  return REAL(f)->pMethods->xShmLock(REAL(f), offset, n, flags);
}
static void map_shm_barrier(sqlite3_file *f) { REAL(f)->pMethods->xShmBarrier(REAL(f)); }
static int map_shm_unmap(sqlite3_file *f, int remove) {
  return REAL(f)->pMethods->xShmUnmap(REAL(f), remove);
}

static const sqlite3_io_methods map_methods = {
    3,           map_close,  map_read,       map_write,       map_truncate,  map_sync,
    map_size,    map_lock,   map_unlock,     map_reserved,    map_control,   map_sector,
    map_device,  map_shm_map, map_shm_lock,  map_shm_barrier, map_shm_unmap, map_fetch,
    map_unfetch,
};

static sqlite3_vfs *below;

static int map_open(sqlite3_vfs *vfs, const char *path, sqlite3_file *file, int flags, int *out) {
  (void)vfs;
  if (!(flags & SQLITE_OPEN_MAIN_DB)) return below->xOpen(below, path, file, flags, out);
  File *f = (File *)file;
  memset(f, 0, sizeof *f);
  f->real = (sqlite3_file *)&f[1];
  /* SQLite keeps the name until the file is closed. */
  f->path = path;
  int rc = below->xOpen(below, path, f->real, flags, out);
  if (f->real->pMethods) {
    if (f->real->pMethods->iVersion < 3) {
      f->real->pMethods->xClose(f->real);
      return SQLITE_CANTOPEN;
    }
    f->base.pMethods = &map_methods;
  }
  return rc;
}

/* Registers the VFS once and returns its name, or null. */
const char *mm_map_vfs(void) {
  static pthread_mutex_t once = PTHREAD_MUTEX_INITIALIZER;
  static sqlite3_vfs vfs;
  static int ready;
  pthread_mutex_lock(&once);
  if (!ready && (below = sqlite3_vfs_find(0))) {
    vfs = *below;
    vfs.pNext = 0;
    vfs.zName = MM_VFS_NAME;
    vfs.szOsFile = below->szOsFile + (int)sizeof(File);
    vfs.xOpen = map_open;
    ready = sqlite3_vfs_register(&vfs, 0) == SQLITE_OK;
  }
  pthread_mutex_unlock(&once);
  return ready ? MM_VFS_NAME : 0;
}
