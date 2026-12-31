//! Python と同じ書き方で文字にする（数・JSON・CSV・ファイル名）。前の版のファイルと形をそろえるため。

use serde_json::Value;
use std::path::{Path, PathBuf};

/// Python の `repr(float)`。
pub fn float_repr(v: f64) -> String {
    if v.is_nan() {
        return "NaN".into();
    }
    if v.is_infinite() {
        return if v > 0.0 { "Infinity".into() } else { "-Infinity".into() };
    }
    if v == 0.0 {
        return if v.is_sign_negative() { "-0.0".into() } else { "0.0".into() };
    }
    let sci = format!("{v:e}");
    let (mant, exp) = sci.split_once('e').unwrap();
    let exp: i32 = exp.parse().unwrap();
    if (-4..16).contains(&exp) {
        let s = format!("{v}");
        if s.contains('.') { s } else { s + ".0" }
    } else {
        format!("{mant}e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.abs())
    }
}

/// `f"{v:,.{digits}f}"`
pub fn comma_f(v: f64, digits: usize) -> String {
    let s = format!("{:.*}", digits, v.abs());
    let (int, frac) = s.split_once('.').map(|(a, b)| (a, Some(b))).unwrap_or((&s, None));
    let mut out = String::new();
    if v < 0.0 || (v == 0.0 && v.is_sign_negative()) {
        out.push('-');
    }
    out.push_str(&group(int));
    if let Some(f) = frac {
        out.push('.');
        out.push_str(f);
    }
    out
}

fn group(int: &str) -> String {
    let n = int.len();
    let mut out = String::with_capacity(n + n / 3);
    for (i, c) in int.chars().enumerate() {
        if i > 0 && (n - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// `f"{n:,}"`
pub fn comma(n: impl Into<i128>) -> String {
    let n: i128 = n.into();
    let g = group(&n.unsigned_abs().to_string());
    if n < 0 { format!("-{g}") } else { g }
}

/// `f"{v:g}"`
pub fn fmt_g(v: f64) -> String {
    if v == 0.0 {
        return if v.is_sign_negative() { "-0".into() } else { "0".into() };
    }
    let sci = format!("{v:.5e}");
    let (mant, exp) = sci.split_once('e').unwrap();
    let exp: i32 = exp.parse().unwrap();
    let trim = |s: &str| if s.contains('.') { s.trim_end_matches('0').trim_end_matches('.').to_string() } else { s.to_string() };
    if (-4..6).contains(&exp) {
        trim(&format!("{:.*}", (5 - exp).max(0) as usize, v))
    } else {
        format!("{}e{}{:02}", trim(mant), if exp < 0 { '-' } else { '+' }, exp.abs())
    }
}

/// Python の `repr(str)`（エラーの文に入るファイル名など）。
pub fn str_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::new();
    out.push(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => out.push_str(&format!("\\x{:02x}", c as u32)),
            '\u{3000}' => out.push_str("\\u3000"),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn json_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn json_into(v: &Value, indent: Option<usize>, level: usize, out: &mut String) {
    let newline = |out: &mut String, level: usize| {
        if let Some(n) = indent {
            out.push('\n');
            out.push_str(&" ".repeat(n * level));
        }
    };
    let sep = if indent.is_some() { "," } else { ", " };
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            if n.is_f64() {
                out.push_str(&float_repr(n.as_f64().unwrap()));
            } else {
                out.push_str(&n.to_string());
            }
        }
        Value::String(s) => json_str(s, out),
        Value::Array(a) if a.is_empty() => out.push_str("[]"),
        Value::Object(m) if m.is_empty() => out.push_str("{}"),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(sep);
                }
                newline(out, level + 1);
                json_into(x, indent, level + 1, out);
            }
            newline(out, level);
            out.push(']');
        }
        Value::Object(m) => {
            out.push('{');
            for (i, (k, x)) in m.iter().enumerate() {
                if i > 0 {
                    out.push_str(sep);
                }
                newline(out, level + 1);
                json_str(k, out);
                out.push_str(": ");
                json_into(x, indent, level + 1, out);
            }
            newline(out, level);
            out.push('}');
        }
    }
}

/// `json.dumps(v, ensure_ascii=False)`
pub fn json_dumps(v: &Value) -> String {
    let mut s = String::new();
    json_into(v, None, 0, &mut s);
    s
}

/// `json.dumps(v, ensure_ascii=False, indent=n)`
pub fn json_dumps_indent(v: &Value, n: usize) -> String {
    let mut s = String::new();
    json_into(v, Some(n), 0, &mut s);
    s
}

/// `str(値)`（記録の欄。無い・null は ""）
pub fn text(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Bool(b)) => if *b { "True".into() } else { "False".into() },
        Some(x) => json_dumps(x),
    }
}

/// `csv.writer` の 1 行（QUOTE_MINIMAL、行末は CRLF）。
pub fn csv_row<S: AsRef<str>>(fields: &[S]) -> String {
    let mut out = String::new();
    for (i, f) in fields.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        let f = f.as_ref();
        if f.contains([',', '"', '\r', '\n']) || (fields.len() == 1 && f.is_empty()) {
            out.push('"');
            out.push_str(&f.replace('"', "\"\""));
            out.push('"');
        } else {
            out.push_str(f);
        }
    }
    out.push_str("\r\n");
    out
}

/// Python の文字モードの書き込み（Windows では改行が CRLF になる）。前の版のファイルと同じ形にする。
pub fn text_mode(s: &str) -> String {
    if cfg!(windows) { s.replace('\n', "\r\n") } else { s.to_string() }
}

/// 文字モードの読み込み（CRLF・CR を LF に）。
pub fn universal_newlines(s: &str) -> String {
    s.replace("\r\n", "\n").replace('\r', "\n")
}

/// `str.splitlines()`
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut it = s.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        if matches!(c, '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}') {
            out.push(&s[start..i]);
            start = i + c.len_utf8();
            if c == '\r' {
                if let Some(&(j, '\n')) = it.peek() {
                    it.next();
                    start = j + 1;
                }
            }
        }
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

/// 先頭から n 文字（文字の途中で切らない）
pub fn head(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

// ---------------------------------------------------------------- pathlib の決まり

pub fn name(p: &Path) -> String {
    let n = p.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    if cfg!(windows) && n.chars().count() == 2 && n.ends_with(':') { String::new() } else { n } // 「ß:」のような、文字がドライブでも名前は無い
}

/// `Path.suffix`（".jpg"。無ければ ""）
pub fn suffix(p: &Path) -> String {
    let n = name(p);
    match n.rfind('.') {
        Some(i) if i > 0 && i < n.len() - 1 => n[i..].to_string(),
        _ => String::new(),
    }
}

/// `Path.stem`
pub fn stem(p: &Path) -> String {
    let n = name(p);
    let s = suffix(p);
    n[..n.len() - s.len()].to_string()
}

pub fn with_name(p: &Path, name: &str) -> PathBuf {
    p.parent().map(|d| d.join(name)).unwrap_or_else(|| PathBuf::from(name))
}

pub fn disp(p: &Path) -> String {
    let s = p.to_string_lossy();
    if cfg!(windows) { s.replace('/', "\\") } else { s.into_owned() } // Python の Path と同じ見え方
}

/// `os.path.abspath`（リンクはたどらない）
pub fn abspath(p: &Path) -> PathBuf {
    std::path::absolute(p).map(|q| {
        let mut out = PathBuf::new();
        for c in q.components() {
            match c {
                std::path::Component::ParentDir => { out.pop(); }
                std::path::Component::CurDir => {}
                c => out.push(c),
            }
        }
        out
    }).unwrap_or_else(|_| p.to_path_buf())
}

/// `os.path.normcase(os.path.abspath(p))`：同じファイルかを比べる鍵
pub fn path_key(p: &Path) -> String {
    let s = disp(&abspath(p));
    if cfg!(windows) { s.replace('/', "\\").to_lowercase() } else { s }
}

/// Python の `round(x)`（ちょうど半分は偶数へ）
pub fn round(x: f64) -> i64 {
    x.round_ties_even() as i64
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn numbers_look_like_python() {
        assert_eq!(float_repr(1.0), "1.0");
        assert_eq!(float_repr(1e16), "1e+16");
        assert_eq!(float_repr(1.5e-7), "1.5e-07");
        assert_eq!(float_repr(0.0001), "0.0001");
        assert_eq!(float_repr(123456789012345.6), "123456789012345.6");
        assert_eq!(comma_f(1234567.25, 1), "1,234,567.2");
        assert_eq!(comma(-1234), "-1,234");
        assert_eq!(fmt_g(0.5), "0.5");
        assert_eq!(fmt_g(30.0), "30");
        assert_eq!(fmt_g(1234567.0), "1.23457e+06");
    }

    #[test]
    fn json_csv_and_paths() {
        assert_eq!(json_dumps(&json!({"a": [1, 2.0, null], "b": "あ\n"})), "{\"a\": [1, 2.0, null], \"b\": \"あ\\n\"}");
        assert_eq!(json_dumps_indent(&json!({"a": [1], "b": {}}), 2), "{\n  \"a\": [\n    1\n  ],\n  \"b\": {}\n}");
        assert_eq!(csv_row(&["a", "b,c", "d\"e", ""]), "a,\"b,c\",\"d\"\"e\",\r\n");
        assert_eq!(suffix(Path::new("a.tar.gz")), ".gz");
        assert_eq!(suffix(Path::new(".bash")), "");
        assert_eq!(stem(Path::new("x/a.")), "a.");
        assert_eq!(splitlines("a\r\nb\nc"), vec!["a", "b", "c"]);
    }
}
