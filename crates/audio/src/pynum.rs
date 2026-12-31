//! Python の数の計算と 1 ビットも違わないようにするための部品。
//!
//! math.log10 と ** は C の関数の結果なので、Python（python312.dll → ucrtbase.dll）と同じ関数を直接呼ぶ。
//! Rust の powf・log10 はコンパイラが別の関数（exp10 など）や定数に置き換えることがあり、最後の 1 桁が変わりうる。

use std::hint::black_box;

use pc_base::errors::{Kind, PcError, Result};

#[cfg(not(windows))]
mod c {
    extern "C" {
        fn log10(x: f64) -> f64;
        fn pow(x: f64, y: f64) -> f64;
    }
    pub fn functions() -> (unsafe extern "C" fn(f64) -> f64, unsafe extern "C" fn(f64, f64) -> f64) { (log10, pow) }
}

#[cfg(windows)]
mod c {
    use std::sync::OnceLock;
    use windows::core::{s, w};
    use windows::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryExW, LOAD_LIBRARY_SEARCH_SYSTEM32};

    type Log10 = unsafe extern "C" fn(f64) -> f64;
    type Pow = unsafe extern "C" fn(f64, f64) -> f64;
    extern "C" {
        fn log10(x: f64) -> f64;
        fn pow(x: f64, y: f64) -> f64;
    }

    /// ucrtbase.dll は Windows 10 以降に必ずある（無ければ EXE に入っているものを使う）
    pub fn functions() -> (Log10, Pow) {
        static F: OnceLock<(Log10, Pow)> = OnceLock::new();
        *F.get_or_init(|| unsafe {
            let found = LoadLibraryExW(w!("ucrtbase.dll"), None, LOAD_LIBRARY_SEARCH_SYSTEM32).ok()
                .and_then(|dll| Some((GetProcAddress(dll, s!("log10"))?, GetProcAddress(dll, s!("pow"))?)));
            match found {
                Some((l, p)) => (std::mem::transmute::<_, Log10>(l), std::mem::transmute::<_, Pow>(p)),
                None => (log10 as Log10, pow as Pow),
            }
        })
    }
}

/// `math.log10(x)`（x > 0）
pub fn log10(x: f64) -> f64 { unsafe { black_box(c::functions().0)(black_box(x)) } }

/// `x ** y`
pub fn pow(x: f64, y: f64) -> f64 { unsafe { black_box(c::functions().1)(black_box(x), black_box(y)) } }

/// `10 ** x`
pub fn pow10(x: f64) -> f64 { pow(10.0, x) }

/// `max(a, b)`（同じ・NaN のときは a）
pub fn max(a: f64, b: f64) -> f64 { if b > a { b } else { a } }
/// `min(a, b)`（同じ・NaN のときは a）
pub fn min(a: f64, b: f64) -> f64 { if b < a { b } else { a } }

/// `int(x)`（0 へ切り捨て）
#[track_caller]
pub fn int(x: f64) -> Result<i64> {
    if x.is_nan() {
        return Err(PcError::value("cannot convert float NaN to integer"));
    }
    if x.is_infinite() {
        return Err(PcError::new(Kind::Other("OverflowError"), "cannot convert float infinity to integer"));
    }
    Ok(x as i64)
}

/// `int(round(x))`（半分は偶数へ）
#[track_caller]
pub fn round_int(x: f64) -> Result<i64> { int(x.round_ties_even()) }

/// Python 3.12 の `sum()`：浮動小数点の和は、丸めで落ちた分を足し戻す（Neumaier）。3.11 までとは答えが違う。
#[derive(Debug, Clone, Copy, Default)]
pub struct Sum { total: f64, lost: f64, pub count: usize }

impl Sum {
    pub fn add(&mut self, x: f64) {
        self.count += 1;
        if self.count == 1 {
            self.total = 0.0 + x; // はじめの 0 は整数
            return;
        }
        let t = self.total + x;
        self.lost += if self.total.abs() >= x.abs() { (self.total - t) + x } else { (x - t) + self.total };
        self.total = t;
    }
    pub fn value(&self) -> f64 {
        if self.lost != 0.0 && self.lost.is_finite() { self.total + self.lost } else { self.total }
    }
    /// `sum(x) / len(x)`
    pub fn mean(&self) -> f64 { self.value() / self.count as f64 }
}

pub fn sum(values: impl IntoIterator<Item = f64>) -> f64 {
    let mut s = Sum::default();
    values.into_iter().for_each(|v| s.add(v));
    s.value()
}

/// `f"{v:.{digits}f}"`
pub fn fixed(v: f64, digits: usize) -> String { if v.is_nan() { "nan".into() } else { format!("{v:.digits$}") } }
/// `f"{v:+.{digits}f}"`
pub fn signed(v: f64, digits: usize) -> String { if v.is_nan() { "+nan".into() } else { format!("{v:+.digits$}") } }
/// `f"{v:g}"`
pub fn general(v: f64) -> String { if v.is_finite() { pc_base::py::fmt_g(v) } else { fixed(v, 0) } }

fn is_nd(c: char) -> bool {
    thread_local!(static ND: regex::Regex = regex::Regex::new(r"^\d$").unwrap());
    if c.is_ascii() { c.is_ascii_digit() } else { ND.with(|r| r.is_match(c.encode_utf8(&mut [0; 4]))) }
}

/// 数字 1 文字の値（全角などの数字も。並びは 0 から始まる 10 個ずつ）
pub fn digit(c: char) -> Option<u32> {
    if !is_nd(c) {
        return None;
    }
    if c.is_ascii() {
        return c.to_digit(10);
    }
    let mut n = 0;
    while char::from_u32(c as u32 - n - 1).is_some_and(is_nd) {
        n += 1;
    }
    Some(n % 10)
}

/// 数字を半角にする
pub fn ascii_digits(s: &str) -> String {
    s.chars().map(|c| digit(c).map(|d| (b'0' + d as u8) as char).unwrap_or(c)).collect()
}

/// `str.strip()`
pub fn strip(s: &str) -> &str { s.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)) }

/// `float(文字)`。数字でなければ None
pub fn float(text: &str) -> Option<f64> {
    let t = ascii_digits(strip(text));
    let b = t.as_bytes();
    // 桁の区切りの _ は、数字と数字の間だけ
    let digit_at = |i: usize| b.get(i).is_some_and(u8::is_ascii_digit);
    if (0..b.len()).any(|i| b[i] == b'_' && !(i > 0 && digit_at(i - 1) && digit_at(i + 1))) {
        return None;
    }
    t.replace('_', "").parse().ok()
}
