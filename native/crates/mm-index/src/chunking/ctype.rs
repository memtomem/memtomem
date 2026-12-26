//! The character classes grammar scanners ask libc for (`iswspace`, `iswalpha`).
//!
//! They follow `LC_CTYPE`, which Python sets from the environment at startup and a Rust program
//! leaves at "C". A here-document delimiter or an identifier would end at another place there.

#[cfg(all(unix, not(target_env = "musl")))]
mod imp {
    use std::marker::PhantomData;
    use std::sync::OnceLock;

    /// Python's choice: the environment's locale, and a UTF-8 one in place of "C" unless
    /// `LC_ALL` asks for "C". 0 is no locale to set.
    fn chosen() -> usize {
        static LOCALE: OnceLock<usize> = OnceLock::new();
        *LOCALE.get_or_init(|| {
            let var = |name| std::env::var(name).ok().filter(|v| !v.is_empty());
            let all = var("LC_ALL");
            let named = all
                .clone()
                .or_else(|| var("LC_CTYPE"))
                .or_else(|| var("LANG"));
            let mut names = Vec::new();
            if named.is_some_and(|n| n != "C" && n != "POSIX") {
                names.push(c"");
            }
            if all.is_none() {
                names.extend([c"C.UTF-8", c"C.utf8", c"UTF-8"]);
            }
            names
                .into_iter()
                // SAFETY: the name is a C string and no base locale is passed.
                .map(|n| unsafe {
                    libc::newlocale(libc::LC_CTYPE_MASK, n.as_ptr(), std::ptr::null_mut())
                })
                .find(|l| !l.is_null())
                .map_or(0, |l| l as usize)
        })
    }

    /// Holds the locale on this thread only; other threads and `setlocale` are untouched.
    pub struct Guard(libc::locale_t, PhantomData<*const ()>);

    pub fn enter() -> Guard {
        let previous = match chosen() {
            0 => std::ptr::null_mut(),
            // SAFETY: `chosen` made this locale and it is never freed.
            locale => unsafe { libc::uselocale(locale as libc::locale_t) },
        };
        Guard(previous, PhantomData)
    }

    impl Drop for Guard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                // SAFETY: the value `uselocale` returned on this thread.
                unsafe { libc::uselocale(self.0) };
            }
        }
    }
}

#[cfg(target_env = "musl")]
mod imp {
    use std::marker::PhantomData;
    use std::sync::OnceLock;

    pub struct Guard(bool, PhantomData<*const ()>);

    /// Whether Python stays in the locale "C": only `LC_ALL` can ask for that. The classes of
    /// every other locale are the same. A locale that `LC_ALL` names and the machine does not
    /// have leaves Python in "C" too; that case is not seen here.
    pub fn enter() -> Guard {
        static ASCII: OnceLock<bool> = OnceLock::new();
        let ascii = *ASCII.get_or_init(|| {
            std::env::var("LC_ALL").is_ok_and(|name| name == "C" || name == "POSIX")
        });
        Guard(mm_grammars::ctype::ascii_only(ascii), PhantomData)
    }

    impl Drop for Guard {
        fn drop(&mut self) {
            mm_grammars::ctype::ascii_only(self.0);
        }
    }
}

#[cfg(not(unix))]
mod imp {
    pub struct Guard;

    /// The Windows runtime classifies characters past U+00FF by Unicode in every locale.
    pub fn enter() -> Guard {
        Guard
    }
}

pub use imp::enter;
