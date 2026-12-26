//! The repacked grammars against the crates they come from: node by node, on programs damaged at
//! every kind of place, so that error recovery reads rare states too.

use mm_grammars as mm;
use tree_sitter::{Language, Parser, Tree};

const TEXTS: [(&str, &str); 14] = [
    (
        "bash",
        "f () {\n  cat <<'E'\n}\nE\n  case $1 in a) g() { :; } ;; esac\n  echo \"${x:-\"}\"}\" $(ls | wc) > /dev/null\n}\nfor i in 1 2; do [[ -f $i ]] && f; done\n",
    ),
    (
        "c",
        "#define M(a) do { a; } while (0)\n#ifdef X\nstatic inline int (*f(int a, ...))(void) { char *s = \"}\"; switch (a) { case '}': return 0; } }\n#endif\nstruct s { int a : 3; } t = { .a = 1 };\n",
    ),
    (
        "c_sharp",
        "namespace A.B;\n[Attr(\"}\")]\npublic partial class N<T> : Base where T : new() {\n  public int P { get; set; } = 1;\n  public static N<T> operator +(N<T> a, int b) => a;\n  async Task M() { var s = $\"{x}{{\"; await foreach (var q in z) { } }\n  record R(int A);\n}\n",
    ),
    (
        "cpp",
        "namespace a::b { template <class T, int N = (1 > 0)> struct S<T*> : public B<T> { S() : x{1} {} ~S(); auto operator()(T t) const -> int { return [&] { return 1; }(); } }; }\nusing X = decltype(R\"(})\");\n",
    ),
    (
        "go",
        "package main\nfunc N[T any](a T, f func() error) (r struct{ X int }, err error) {\n\tdefer func() { recover() }()\n\ts := `}{`\n\tselect { case <-c: }\n\treturn\n}\ntype (\n\tA int\n\tB struct{}\n)\n",
    ),
    (
        "java",
        "@A(\"}\") public sealed class N<T> extends B implements C permits D {\n  static { x(); }\n  <U> U m(U u) throws E { return new Object() { int k() { return switch (u) { case 1 -> 2; default -> 3; }; } }; }\n  record R(int a) {}\n}\n",
    ),
    (
        "javascript",
        "class N extends A { static #p = {}; static { x(); } async *m() { return { f() {}, g: () => {} } } }\nconst t = `a ${b} }`, r = /[/]}/g;\nexport default <A b={c}>{d}</A>;\n",
    ),
    (
        "kotlin",
        "@A(\"}\") sealed class N<T : Any>(val a: Int = 1) : B(a), C by d {\n  init { x() }\n  suspend fun <U> T.m(u: U): U = when (u) { is T -> u else -> \"${a}}\" as U }\n  enum class Z { P { fun q() {} } }\n}\n",
    ),
    (
        "python",
        "@d\nclass N(B):\n    '''C'''\n    async def m(self, *a, b=(1, 2)) -> 'x':\n        async with a as b:\n            return f'{a!r:>{w}} {b}'\nmatch x:\n    case [1, *r]:\n        pass\n",
    ),
    (
        "ruby",
        "class N::In < Struct.new(:a)\n  class << self\n    def m(*a, k: 1, &b) = a.map { |x| \"#{x} end\" }\n  end\n  def ==(o)\n    x = <<~T\n      end\n    T\n    yield if o\n  end\nend\n%w[a b].each do |q| puts q end\n",
    ),
    (
        "rust",
        "#[derive(A)]\npub(crate) impl<'a, T: 'a + X> Tr<T> for N<'a, T> where T: Y { type Z = u8; const C: &'static str = r#\"}\"#; async unsafe fn m(&mut self) -> impl Fn() { || { fn q() {} } } }\nmacro_rules! mm { ($a:expr) => { $a }; }\n",
    ),
    (
        "swift",
        "@available(iOS 1, *) public final class N<T>: B, C where T: D {\n  var p: Int { get { 1 } set { x() } }\n  func m<U>(_ u: U, with a: Int = 1) async throws -> [U] { return u.map { $0 } }\n  enum Z: String { case a = \"\\(b)}\"; indirect case c(Z) }\n}\n#if os(X)\nimport F\n#endif\n",
    ),
    (
        "tsx",
        "export const N = (p: P) => (<><A b={p.c} {...d}>{p.x ? <B/> : 'x'}</A></>);\ninterface Q<T> { a?: T }\n",
    ),
    (
        "typescript",
        "@dec() export class N<T extends {a: 1}> implements I { constructor(private a: string) { super() } get v(): T { return this.t! as T } }\nnamespace N.M { export const x = <T,>(y: T) => y }\ndeclare module 'z' { }\n",
    ),
];

fn original(name: &str) -> Option<Language> {
    Some(match name {
        "bash" => tree_sitter_bash::LANGUAGE.into(),
        "c" => tree_sitter_c::LANGUAGE.into(),
        "c_sharp" => tree_sitter_c_sharp::LANGUAGE.into(),
        "cpp" => tree_sitter_cpp::LANGUAGE.into(),
        "go" => tree_sitter_go::LANGUAGE.into(),
        "java" => tree_sitter_java::LANGUAGE.into(),
        "javascript" => tree_sitter_javascript::LANGUAGE.into(),
        "kotlin" => tree_sitter_kotlin_ng::LANGUAGE.into(),
        "python" => tree_sitter_python::LANGUAGE.into(),
        "ruby" => tree_sitter_ruby::LANGUAGE.into(),
        "rust" => tree_sitter_rust::LANGUAGE.into(),
        "swift" => tree_sitter_swift::LANGUAGE.into(),
        "tsx" => tree_sitter_typescript::LANGUAGE_TSX.into(),
        "typescript" => tree_sitter_typescript::LANGUAGE_TYPESCRIPT.into(),
        _ => return None,
    })
}

type Seen = (u16, u16, usize, usize, bool, bool, bool, Option<u16>);

fn nodes(tree: &Tree) -> Vec<Seen> {
    let mut out = Vec::new();
    let mut c = tree.walk();
    loop {
        let n = c.node();
        out.push((
            n.kind_id(),
            n.parse_state(),
            n.start_byte(),
            n.end_byte(),
            n.is_named(),
            n.is_error(),
            n.is_missing(),
            c.field_id().map(Into::into),
        ));
        if c.goto_first_child() {
            continue;
        }
        while !c.goto_next_sibling() {
            if !c.goto_parent() {
                return out;
            }
        }
    }
}

#[test]
fn every_grammar_parses_as_its_crate_does() {
    let mut state = 1u64;
    let mut draw = |n: usize| {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        (state >> 33) as usize % n.max(1)
    };
    let all: Vec<&str> = mm::ALL.iter().map(|g| g.name()).collect();
    assert_eq!(all, TEXTS.map(|t| t.0));
    for (g, (name, text)) in mm::ALL.iter().zip(TEXTS) {
        let other = original(name).expect("a crate for each grammar");
        let ours = g.language();
        assert_ne!(ours.node_kind_count(), 0, "{name}");
        assert_eq!(
            ours.parse_state_count(),
            other.parse_state_count(),
            "{name}"
        );
        let (mut a, mut b) = (Parser::new(), Parser::new());
        a.set_language(&ours).expect(name);
        b.set_language(&other).expect(name);
        for round in 0..300 {
            let mut s: Vec<char> = text.repeat(1 + round % 2).chars().collect();
            for _ in 0..round.min(6) {
                let (at, more) = (draw(s.len()), draw(12));
                let end = (at + more).min(s.len());
                match draw(3) {
                    0 => drop(s.drain(at..end)),
                    1 => {
                        let piece = s[at..end].to_vec();
                        let to = draw(s.len());
                        s.splice(to..to, piece);
                    }
                    _ => s.insert(
                        at,
                        ['{', '}', '(', '"', '\n', '\u{ac00}', ';', '<'][draw(8)],
                    ),
                }
            }
            let s: String = s.into_iter().collect();
            let (x, y) = (a.parse(&s, None), b.parse(&s, None));
            let (x, y) = (x.expect("a tree"), y.expect("a tree"));
            assert!(nodes(&x).len() > 1 || s.len() < 40, "{name}: {s}");
            assert!(nodes(&x) == nodes(&y), "{name}: {s}");
        }
    }
}

#[test]
fn threads_share_one_copy() {
    let made: Vec<_> = std::thread::scope(|s| {
        let all: Vec<_> = (0..8).map(|_| s.spawn(|| mm::GO.language())).collect();
        all.into_iter()
            .map(|t| t.join().expect("a language"))
            .collect()
    });
    assert!(made.iter().all(|l| *l == made[0]));
}
