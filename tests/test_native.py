import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from carryon.chunks import LARGEST, SMALLEST, cut, cut_python

pytest.importorskip("carryon_native", reason="the Rust extension is not installed")


@settings(max_examples=40, deadline=None, suppress_health_check=list(HealthCheck))
@given(
    size=st.one_of(
        st.integers(0, 3 * LARGEST), st.sampled_from([SMALLEST, SMALLEST + 1, LARGEST + 1])
    ),
    seed=st.integers(0, 2**32),
    letters=st.sampled_from([1, 2, 16, 256]),  # few letters: long runs, and cuts at the limit
    repeat=st.sampled_from([1, 7, 64, 4096]),
)
def test_rust_cuts_where_python_does(size: int, seed: int, letters: int, repeat: int) -> None:
    short = np.random.default_rng(seed).integers(0, letters, size // repeat + 1, np.uint8)
    data = np.repeat(short, repeat)[:size].tobytes()
    assert cut(data) == cut_python(data)
