//! The library the Python kernel loads through `ctypes` (kernel/record_store.py; rust/SPIKE.md, step M1).
//!
//! A plain C interface: no Python headers and no added crate, so one build serves every CPython of its architecture, the
//! free-threaded one included, and `ctypes` releases the interpreter lock for the whole of a call. Every function
//! catches a panic at the boundary (built under the `ext` profile, which unwinds) and answers an error.

use std::fs::File;
use std::mem::ManuallyDrop;
use std::os::fd::{FromRawFd, RawFd};
use std::panic::catch_unwind;

use romp_transcript::index::{Index, index_file};

/// Bumped whenever a signature or `RompIndex` changes; the kernel refuses a library of another version.
pub const ABI: u32 = 1;

/// One index. The arrays belong to it: the caller copies what it keeps and hands it back to `romp_index_free`.
#[repr(C)]
pub struct RompIndex {
    /// 0, or why there is no index: an errno, or -1 for anything else (a line of 4 GiB, a panic).
    pub status: i32,
    pub crc: u32,
    pub consumed: u64,
    pub seen: u64,
    /// How many records: `offs` holds two values for each, `crcs` one.
    pub records: u64,
    pub offs: *const i64,
    pub crcs: *const u32,
    held: Option<Box<Index>>,
}

#[unsafe(no_mangle)]
pub extern "C" fn romp_ext_abi() -> u32 {
    ABI
}

/// Index the open file `fd` from `start` for at most `limit` bytes, continuing `crc`. Borrows `fd`: it is neither closed
/// nor moved. Never null.
#[unsafe(no_mangle)]
pub extern "C" fn romp_index_fd(fd: RawFd, start: u64, limit: u64, crc: u32) -> *mut RompIndex {
    let got = catch_unwind(|| {
        if fd < 0 {
            return Err(-1);
        }
        // SAFETY: the caller keeps `fd` open for the call; ManuallyDrop keeps this borrow from closing it.
        let file = ManuallyDrop::new(unsafe { File::from_raw_fd(fd) });
        index_file(&file, start, limit, crc).map_err(|e| e.raw_os_error().unwrap_or(-1))
    });
    let answer = match got {
        Ok(Ok(ix)) => {
            let ix = Box::new(ix);
            RompIndex {
                status: 0,
                crc: ix.crc,
                consumed: ix.consumed,
                seen: ix.seen,
                records: ix.crcs.len() as u64,
                offs: ix.offs.as_ptr(),
                crcs: ix.crcs.as_ptr(),
                held: Some(ix),
            }
        }
        failed => RompIndex {
            status: failed.ok().and_then(Result::err).unwrap_or(-1),
            crc: 0,
            consumed: 0,
            seen: 0,
            records: 0,
            offs: std::ptr::null(),
            crcs: std::ptr::null(),
            held: None,
        },
    };
    Box::into_raw(Box::new(answer))
}

/// Free an index `romp_index_fd` answered. Null is ignored.
///
/// # Safety
/// `p` is null or came from `romp_index_fd` and has not been freed.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn romp_index_free(p: *mut RompIndex) {
    if !p.is_null() {
        // SAFETY: the caller's promise above.
        drop(unsafe { Box::from_raw(p) });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_bad_descriptor_is_an_error_not_an_abort() {
        for fd in [-1, 1 << 20] {
            let p = romp_index_fd(fd, 0, 10, 0);
            let ix = unsafe { &*p };
            assert_ne!(ix.status, 0);
            assert!(ix.offs.is_null() && ix.held.is_none());
            unsafe { romp_index_free(p) };
        }
        unsafe { romp_index_free(std::ptr::null_mut()) };
    }
}
