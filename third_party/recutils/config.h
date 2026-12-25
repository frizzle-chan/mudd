/* What recutils' ./configure would find on Linux (glibc 2.28 or later) and on
   macOS, written by hand: only what the files listed in recutils.BUILD.bazel
   look at. src/config.h.in, from the tarball, brings the compiler macros and
   #undefs everything else.

   Left out, as nothing here uses them: translations, encrypted fields
   (libgcrypt), fields of type uuid, descriptors fetched by URL (libcurl), and
   line editing in the interactive prompts (readline).  */

#ifndef MUDD_RECUTILS_CONFIG_H
#define MUDD_RECUTILS_CONFIG_H

#include "src/config.h.in"

#define _GNU_SOURCE 1
#define _DARWIN_C_SOURCE 1

#define PACKAGE "recutils"
#define PACKAGE_NAME "GNU recutils"
#define PACKAGE_VERSION "1.9"
#define PACKAGE_BUGREPORT "bug-recutils@gnu.org"
#define PACKAGE_URL "https://www.gnu.org/software/recutils/"
#define VERSION PACKAGE_VERSION
#define LOCALEDIR ""

#define FLEXIBLE_ARRAY_MEMBER
#define GNULIB_CLOSE_STREAM 1
#define GNULIB_XALLOC 1
#define GNULIB_XALLOC_DIE 1
#define HAVE_CHOWN 1
#define HAVE_CLOCK_GETTIME 1
#define HAVE_DECL_GETC_UNLOCKED 1
#define HAVE_FCHMOD 1
#define HAVE_FUTIMENS 1
#define HAVE_LANGINFO_CODESET 1
#define HAVE_LINK 1
#define HAVE_MBSINIT 1
#define HAVE_STRUCT_TM_TM_GMTOFF 1
#define HAVE_STRUCT_TM_TM_ZONE 1
#define HAVE_TERMIOS_H 1
#define HAVE_TM_GMTOFF 1
#define HAVE_TM_ZONE 1
#define HAVE_TZSET 1
#define HAVE_UTIMENSAT 1
#define my_strftime nstrftime

#ifdef __APPLE__
# define HAVE_DECL_STRERROR_R 1
# define HAVE_GETEGID 1
# define HAVE_GETPROGNAME 1
# define HAVE_STRUCT_STAT_ST_ATIMESPEC_TV_NSEC 1
#else
# define HAVE_DECL_PROGRAM_INVOCATION_NAME 1
# define HAVE_DECL___FPENDING 1
# define HAVE_EUIDACCESS 1
# define HAVE_EXPLICIT_BZERO 1
# define HAVE_STDIO_EXT_H 1
# define HAVE_STRUCT_STAT_ST_ATIM_TV_NSEC 1
# define TYPEOF_STRUCT_STAT_ST_ATIM_IS_STRUCT_TIMESPEC 1
#endif

#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#define O_BINARY 0

/* Gnulib's <time.h> declares these; lib/time_rz.c has them.  */
typedef struct tm_zone *timezone_t;
timezone_t tzalloc (char const *);
void tzfree (timezone_t);
struct tm *localtime_rz (timezone_t, time_t const *, struct tm *);
time_t mktime_z (timezone_t, struct tm *);

/* In src/rec-sex-lex.c, called without a declaration.  */
int sexlex_init ();
void sexset_extra ();
int sexlex_destroy ();
int sexlex ();

#ifdef __APPLE__
/* What glibc has and macOS lacks comes from Gnulib, regular expressions
   included, so that they mean the same on both.  */
struct random_data
{
  int32_t *fptr, *rptr, *state;
  int rand_type, rand_deg, rand_sep;
  int32_t *end_ptr;
};
int initstate_r (unsigned int, char *, size_t, struct random_data *);
int random_r (struct random_data *, int32_t *);
int setstate_r (char *, struct random_data *);
int srandom_r (unsigned int, struct random_data *);

ssize_t copy_file_range (int, off_t *, int, off_t *, size_t, unsigned int);
int euidaccess (char const *, int);
void explicit_bzero (void *, size_t);
int group_member (gid_t);
void *reallocarray (void *, size_t, size_t);
char *secure_getenv (char const *);

# define GRND_NONBLOCK 1
# define GRND_RANDOM 2
ssize_t getrandom (void *, size_t, unsigned int);

# define _REGEX_INCLUDE_LIMITS_H 1
# define _REGEX_LARGE_OFFSETS 1
# define re_compile_fastmap rpl_re_compile_fastmap
# define re_compile_pattern rpl_re_compile_pattern
# define re_match rpl_re_match
# define re_match_2 rpl_re_match_2
# define re_search rpl_re_search
# define re_search_2 rpl_re_search_2
# define re_set_registers rpl_re_set_registers
# define re_set_syntax rpl_re_set_syntax
# define re_syntax_options rpl_re_syntax_options
# define regcomp rpl_regcomp
# define regerror rpl_regerror
# define regexec rpl_regexec
# define regfree rpl_regfree

/* Macros of glibc's <sys/cdefs.h>.  */
# define __always_inline inline __attribute__ ((__always_inline__))
# define __attribute_maybe_unused__ __attribute__ ((__unused__))
# define __attribute_noinline__ __attribute__ ((__noinline__))
# define __attribute_nonnull__(args)
# define __attribute_warn_unused_result__
# define __glibc_likely(condition) (condition)
# define __glibc_unlikely(condition) (condition)
# define libc_hidden_proto(name)
# define _GL_ARG_NONNULL(args)
# define _GL_ATTRIBUTE_FORMAT_PRINTF_STANDARD(string, first)
#endif

#endif
