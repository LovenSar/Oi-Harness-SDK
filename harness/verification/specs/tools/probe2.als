// 阴性对照：断言“所有 A 的 f 都大于 5”没有事实支撑，
// 求解器应当找到 f <= 5 的实例并报 SAT。用于验证工具链能检出反例。
module probe2

sig A { f: Int }

assert allAboveFive {
    all a: A | a.f > 5
}

check allAboveFive for 3
