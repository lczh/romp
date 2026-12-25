//! Memory that goes back to the system when it is freed. The allocator of macOS 27 keeps what a large message took for as long as the process
//! lives, 5 MB after one of 900 KB, and a session's server lives for days; so a large block is mapped by itself, and unmapped.
//! This is the whole program's allocator: the bus and the commands have it too.
use std::alloc::{GlobalAlloc, Layout, System};
use std::ffi::{c_int, c_void};
use std::ptr;

const LARGE: usize = 32 << 10;
const PAGE: usize = 4096; // or more: what a mapping is aligned to at least

struct Pages;

#[global_allocator]
static PAGES: Pages = Pages;

unsafe extern "C" {
    fn mmap(at: *mut c_void, len: usize, protection: c_int, flags: c_int, fd: c_int, offset: i64) -> *mut c_void;
    fn munmap(at: *mut c_void, len: usize) -> c_int;
}

/// By the block's own size and alignment, which are the same when it is freed.
fn is_mapped(l: &Layout) -> bool {
    l.size() >= LARGE && l.align() <= PAGE
}

fn map(len: usize) -> *mut u8 {
    const READ_WRITE: c_int = 1 | 2;
    const PRIVATE_ANONYMOUS: c_int = if cfg!(target_os = "macos") { 0x1002 } else { 0x22 };
    // SAFETY: a new mapping, where the system likes, touches nothing that is there.
    let p = unsafe { mmap(ptr::null_mut(), len, READ_WRITE, PRIVATE_ANONYMOUS, -1, 0) };
    if p.addr() == usize::MAX { ptr::null_mut() } else { p.cast() }
}

// SAFETY: each block comes from and goes back to one of the two, told apart by its layout; a mapping is zeroed and aligned to a page.
unsafe impl GlobalAlloc for Pages {
    unsafe fn alloc(&self, l: Layout) -> *mut u8 {
        if is_mapped(&l) { map(l.size()) } else { unsafe { System.alloc(l) } }
    }

    unsafe fn alloc_zeroed(&self, l: Layout) -> *mut u8 {
        if is_mapped(&l) { map(l.size()) } else { unsafe { System.alloc_zeroed(l) } }
    }

    unsafe fn dealloc(&self, p: *mut u8, l: Layout) {
        if is_mapped(&l) {
            unsafe { munmap(p.cast(), l.size()) };
        } else {
            unsafe { System.dealloc(p, l) };
        }
    }

    unsafe fn realloc(&self, p: *mut u8, l: Layout, size: usize) -> *mut u8 {
        // the caller vouches for the new size, as for the old
        let new = unsafe { Layout::from_size_align_unchecked(size, l.align()) };
        if !is_mapped(&l) && !is_mapped(&new) {
            return unsafe { System.realloc(p, l, size) };
        }
        let to = unsafe { self.alloc(new) };
        if !to.is_null() {
            unsafe {
                ptr::copy_nonoverlapping(p, to, l.size().min(size));
                self.dealloc(p, l);
            }
        }
        to
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_block_keeps_what_is_in_it_as_it_grows_and_shrinks() {
        let is = |v: &[u32], n: u32| v.iter().copied().eq(0..n);
        let mut v = Vec::new();
        for i in 0..200_000 {
            v.push(i);
        }
        assert!(is(&v, 200_000));
        for n in [100_000, 9_000, 8_192, 8_191, 10] {
            v.truncate(n as usize);
            v.shrink_to_fit();
            assert!(is(&v, n));
        }
        v.reserve_exact(LARGE);
        assert!(is(&v, 10) && vec![0u8; 3 * LARGE + 1].iter().all(|b| *b == 0));
        #[repr(align(65536))]
        struct Wide([u8; 65536]);
        let wide = Box::new(Wide([1; 65536]));
        assert!((&raw const *wide).addr().is_multiple_of(65536) && wide.0.iter().all(|b| *b == 1));
    }
}
