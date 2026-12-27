//! Windows paths as text, against answers of Python (`native/tools/ntpath_cases.py`).

use mm_core::ntpath::{anchor, isabs, join, normpath, pure_path, split, splitroot};

#[test]
fn odd_spellings_are_read_as_python_reads_them() {
    let cases: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/ntpath.json")).unwrap();
    let paths = cases["paths"].as_array().unwrap();
    assert!(paths.len() > 500);
    for case in paths {
        let p = case[0].as_str().unwrap();
        let (drive, root, rest) = splitroot(p);
        let (head, name) = split(p);
        let ours = serde_json::json!([
            p,
            [drive, root, rest],
            normpath(p),
            [head, name],
            isabs(p),
            pure_path(p),
            anchor(p),
        ]);
        assert_eq!(&ours, case);
    }
    for case in cases["joins"].as_array().unwrap() {
        let (a, b) = (case[0].as_str().unwrap(), case[1].as_str().unwrap());
        assert_eq!(join(a, b), case[2].as_str().unwrap(), "{a:?} {b:?}");
    }
}
