//! The compiled form against the library on one invented vocabulary.

use mm_tokens::{Tokenizer, Vocabulary, load_with};
use tokenizers::Model;

/// A small generator, so that a failure can be repeated.
struct Dice(u64);

impl Dice {
    fn below(&mut self, n: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 % n as u64) as usize
    }
}

const PIECES: [&str; 24] = [
    "\u{2581}", "a", "b", "c", "e", "n", "t", ".", "가", "나", "다", "é", "e\u{301}", "ﬁ", "漢",
    "字", "😀", "\u{200d}", "<", ">", "0", "9", "Ⅳ", "ß",
];

fn made(dice: &mut Dice, longest: usize) -> String {
    (0..=dice.below(longest))
        .map(|_| PIECES[dice.below(PIECES.len())])
        .collect()
}

fn source(dice: &mut Dice) -> serde_json::Value {
    let mut vocab = vec![
        serde_json::json!(["<s>", 0.0]),
        serde_json::json!(["<pad>", 0.0]),
        serde_json::json!(["</s>", 0.0]),
        serde_json::json!(["<unk>", 0.0]),
    ];
    let single = PIECES[..9].iter().map(|piece| (*piece).to_owned());
    // Few scores, so that paths tie; repeated tokens; and characters that stay unknown.
    let longer: Vec<String> = (0..25_000).map(|_| made(dice, 7)).collect();
    for token in single.chain(longer).take(25_000) {
        vocab.push(serde_json::json!([
            token,
            -(dice.below(12) as f64) / 2.0 - 1.0
        ]));
    }
    let special = |id: u32, content: &str, lstrip: bool| {
        serde_json::json!({"id": id, "content": content, "single_word": false, "lstrip": lstrip,
            "rstrip": false, "normalized": false, "special": true})
    };
    serde_json::json!({
        "version": "1.0", "truncation": null, "padding": null,
        "added_tokens": [special(0, "<s>", false), special(2, "</s>", false),
            special(3, "<unk>", false), special(25_004, "<mask>", true)],
        "normalizer": {"type": "NFKC"},
        "pre_tokenizer": {"type": "Metaspace", "replacement": "\u{2581}",
            "prepend_scheme": "always", "split": true},
        "post_processor": {"type": "TemplateProcessing",
            "single": [{"SpecialToken": {"id": "<s>", "type_id": 0}},
                {"Sequence": {"id": "A", "type_id": 0}},
                {"SpecialToken": {"id": "</s>", "type_id": 0}}],
            "pair": [{"Sequence": {"id": "A", "type_id": 0}},
                {"SpecialToken": {"id": "</s>", "type_id": 0}},
                {"Sequence": {"id": "B", "type_id": 1}}],
            "special_tokens": {"<s>": {"id": "<s>", "ids": [0], "tokens": ["<s>"]},
                "</s>": {"id": "</s>", "ids": [2], "tokens": ["</s>"]}}},
        "decoder": {"type": "Metaspace", "replacement": "\u{2581}",
            "prepend_scheme": "always", "split": true},
        "model": {"type": "Unigram", "unk_id": 3, "vocab": vocab, "byte_fallback": false}
    })
}

#[test]
fn every_text_is_split_as_the_library_splits_it() {
    let mut dice = Dice(20_261_227);
    let dir = std::env::temp_dir().join(format!("mm-tokens-same-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let file = dir.join("tokenizer.json");
    std::fs::write(&file, source(&mut dice).to_string()).unwrap();
    let cache = dir.join("cache");

    let (library, digest) = load_with(&file, None).unwrap();
    assert!(matches!(library.get_model(), Vocabulary::Library(_)));
    load_with(&file, Some(&cache)).unwrap();
    let (compiled, again) = load_with(&file, Some(&cache)).unwrap();
    assert!(matches!(compiled.get_model(), Vocabulary::Compiled(_)));
    assert_eq!(digest, again);
    assert_eq!(
        library.get_model().get_vocab(),
        compiled.get_model().get_vocab()
    );

    let same = |a: &Tokenizer, b: &Tokenizer, text: &str, pair: &str| {
        for special in [false, true] {
            let ours = b.encode(text, special).unwrap();
            assert_eq!(a.encode(text, special).unwrap(), ours, "{text:?}");
            assert_eq!(b.encode_fast(text, special).unwrap().len(), ours.len());
            assert_eq!(
                a.encode((text, pair), special).unwrap(),
                b.encode((text, pair), special).unwrap()
            );
        }
    };
    same(&library, &compiled, "", " ");
    for _ in 0..4000 {
        let mut text = made(&mut dice, 40);
        for extra in ["<mask>", " ", "\n", "<unk>", "ЖЖ", "Ж", "</s>"] {
            if dice.below(4) == 0 {
                text += extra;
                text += &made(&mut dice, 12);
            }
        }
        same(&library, &compiled, &text, &made(&mut dice, 9));
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_damaged_or_foreign_form_is_made_again() {
    let mut dice = Dice(7);
    let dir = std::env::temp_dir().join(format!("mm-tokens-damage-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let file = dir.join("tokenizer.json");
    std::fs::write(&file, source(&mut dice).to_string()).unwrap();
    let cache = dir.join("cache");
    let (_, digest) = load_with(&file, Some(&cache)).unwrap();
    let form = std::fs::read_dir(&cache)
        .unwrap()
        .map(|e| e.unwrap().path())
        .find(|p| p.to_string_lossy().contains(&digest))
        .unwrap();
    let good = std::fs::read(&form).unwrap();
    for at in [0, 40, good.len() / 2, good.len() - 1] {
        let mut bad = good.clone();
        bad[at] ^= 1;
        std::fs::write(&form, &bad).unwrap();
        load_with(&file, Some(&cache)).unwrap();
        assert_eq!(std::fs::read(&form).unwrap(), good, "byte {at}");
    }
    std::fs::write(&form, &good[..10]).unwrap();
    load_with(&file, Some(&cache)).unwrap();
    assert_eq!(std::fs::read(&form).unwrap(), good);
    std::fs::remove_dir_all(dir).unwrap();
}
