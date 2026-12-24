//! Where carryon cuts data. It must agree with `cut_python` in `carryon/chunks.py` to the byte,
//! because two clients have to cut the same file at the same places.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// The ends of the chunks of `data`. `gear` holds the 256 numbers of the rolling hash.
#[pyfunction]
fn cut(
    py: Python<'_>,
    data: &[u8],
    gear: &[u8],
    smallest: usize,
    largest: usize,
    mask: u32,
) -> PyResult<Vec<usize>> {
    if gear.len() != 1024 || smallest == 0 || largest < smallest {
        return Err(PyValueError::new_err(
            "not a gear table with sensible limits",
        ));
    }
    let mut table = [0u32; 256];
    for (entry, four) in table.iter_mut().zip(gear.chunks_exact(4)) {
        *entry = u32::from_le_bytes([four[0], four[1], four[2], four[3]]);
    }
    Ok(py.allow_threads(|| ends(data, &table, smallest, largest, mask)))
}

fn ends(data: &[u8], gear: &[u32; 256], smallest: usize, largest: usize, mask: u32) -> Vec<usize> {
    let size = data.len();
    let (mut start, mut ends) = (0, Vec::new());
    if size > smallest {
        // A 32-bit gear hash forgets everything older than 32 bytes by itself.
        let mut hash = 0u32;
        for (at, &byte) in data.iter().enumerate() {
            hash = (hash << 1).wrapping_add(gear[usize::from(byte)]);
            if hash & mask != 0 {
                continue;
            }
            let end = at + 1;
            while end - start > largest {
                start += largest;
                ends.push(start);
            }
            if end - start >= smallest && end < size {
                start = end;
                ends.push(start);
            }
        }
    }
    while size - start > largest {
        start += largest;
        ends.push(start);
    }
    if size > 0 {
        ends.push(size);
    }
    ends
}

#[pymodule]
fn carryon_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(cut, module)?)
}
