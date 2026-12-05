"""Fixed, synthetic domain tasks with expected values computed independently of specialist code."""
import math
import statistics

AGENTS = "atlas athena chronos forge muse nexus oracle quantum sentinel titan".split()
LEVELS = ("basic", "intermediate", "advanced")


def cases(agent):
    for j in range(30):
        tier, i = divmod(j, 10)
        n = i + 1
        variant = 2 * tier + (i % 2)
        op, data, expected = globals()[agent](variant, n)
        yield {"id": f"{agent}-{j+1:02}", "difficulty": LEVELS[tier], "operation": op,
               "input": data, "expected": expected}


def atlas(v, n):
    if v == 0:
        return "gross_margin", {"revenue": 200, "gross_profit": n*7}, n*3.5
    if v == 1:
        return "net_margin", {"revenue": 250, "net_income": 10-n*4}, (10-n*4)*0.4
    if v == 2:
        return "cash_flow", {"opening_cash": 20, "inflows": n*3, "outflows": 30-n}, 4*n-10
    if v == 3:
        return "simple_interest", {"principal": 125*n, "rate_pct": 4, "years": 3}, 140*n
    if v == 4:
        return "compound_interest", {"principal": 100*n, "rate_pct": 8, "years": 2, "periods_per_year": 2}, 100*n*1.04**4
    return "balance_sheet", {"assets": 30+n, "liabilities": 10, "equity": 20+n+(n%3)}, "failed" if n%3 else "passed"


def athena(v, n):
    if v == 0:
        return "solve", f"{n}*x+3={5*n+3}", "{5}"
    if v == 1:
        return "convert", [n*18, "km/h", "m/s"], f"{5*n} m/s"
    if v == 2:
        return "determinant", [[n,2],[3,n+1]], str(n*(n+1)-6)
    if v == 3:
        return "factor_roots", f"(x-{n})*(x+{n+1})=0", "{"+str(-n-1)+", "+str(n)+"}"
    if v == 4:
        return "restricted_root", f"(x-{n})/(x-{n})=0", "EmptySet"
    return "singular_inverse", [[n,2*n],[2*n,4*n]], "rejected"


def chronos(v, n):
    if v == 0:
        return "duration", {"minutes":[n,2], "needs":[[],[0]], "slots":1}, n+2
    if v == 1:
        return "duration", {"minutes":[n,12], "needs":[[],[]],"slots":2}, max(n,12)
    if v == 2:
        return "duration", {"minutes":[n,6,4], "needs":[[],[],[0,1]],"slots":2}, max(n,6)+4
    if v == 3:
        return "slack", {"minutes":[15,n,2],"needs":[[],[],[0,1]],"slots":2},15-n
    if v == 4:
        return "serial_finish", {"minutes":[n,3,4],"needs":[[],[],[0,1]],"slots":1}, n+7
    return "cycle", {"minutes":[n,3],"needs":[[1],[0]],"slots":2}, "rejected"


def forge(v, n):
    pad = "\n" * n
    if v == 0:
        return "symbols", pad+f"def sample_{n}():\n    pass\n", [[f"sample_{n}",n+1]]
    if v == 1:
        return "imports", f"import fixture_{n}\nfrom statistics import mean\n", [f"fixture_{n}", "statistics"]
    if v == 2:
        return "entry", pad + ('if __name__ == "__main__":\n    pass\n' if n%3 else "answer = 1\n"), bool(n%3)
    if v == 3:
        return "symbols", pad+"class Team:\n    def member(self): pass\nasync def status(): pass\n", [["Team",n+1],["status",n+3]]
    if v == 4:
        return "unreachable", pad+"def f():\n    return 2\n    output = 3\n", [n+3]
    return "syntax_error", pad+"def report(:\n    pass\n", [n+1]


def muse(v, n):
    rgb = [12*n, 90+n, 230-n]
    if v == 0:
        return "encode", rgb, "#"+"".join(f"{c:02X}" for c in rgb)
    if v == 1:
        return "decode", "#"+"".join(f"{c:02x}" for c in rgb), rgb
    if v == 2:
        return "spacing", n+2, [(n+2)*k for k in (1,2,3,4,6,8,12,16)]
    if v == 3:
        return "contrast", [rgb, rgb], 1.0
    if v == 4:
        def luminance(color):
            s = [x/255 for x in color]
            return sum(w*(c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4)
                       for w,c in zip((.2126,.7152,.0722),s))
        other = [250, 201-n, n]
        lo, hi = sorted([luminance(rgb), luminance(other)])
        return "contrast", [rgb, other], (hi+.05)/(lo+.05)
    return "invalid_tokens", {"theme": ["light","dark","high-contrast"][n%3], "primary": "#"+"".join(f"{c:02x}" for c in rgb)}, "rejected"


def nexus(v, n):
    if v < 2:
        expression = "price * units - cost" if v == 0 else "max(price, cost) - units"
        inputs = {"price": n, "cost": 7, "units": 3}
        return "decision_expression", [expression, inputs], n*3-7 if v == 0 else max(n,7)-3
    data = {"alternatives":[{"id":"a","name":"A"},{"id":"b","name":"B"}],
            "criteria":[{"id":"speed","name":"Speed","weight":n,"direction":"benefit","unit":"points"},
                        {"id":"cost","name":"Cost","weight":11-n,"direction":"cost","unit":"USD"}],
            "scores":{"a":{"speed":12,"cost":12},"b":{"speed":4,"cost":4}},
            "weights_basis":"user_supplied","score_basis":"user_supplied"}
    if v == 2:
        return "weighted_score", data, n/11
    if v == 3:
        return "leader", data, "a" if n>5 else "b"
    if v == 4:
        data["constraints"]=[{"target":"cost","op":"<=","value":6,"unit":"USD","hard":True,"reason":"fixed ceiling"}]
        return "leader", data, "b"
    del data["scores"]["b"]["cost"]
    return "missing_score", data, "rejected"


def oracle(v, n):
    if v == 0:
        return "canonical", f"https://Example.ORG:443/record/{n}#figure", f"https://example.org/record/{n}"
    if v == 1:
        return "canonical", f"http://examPLE.org:8080/study?q={n}#a", f"http://example.org:8080/study?q={n}"
    docs = [f"Violet sample {n} weighed {n+2} grams.", f"Amber record {n} counted {n+10} seeds."]
    if v == 2:
        return "retrieve", {"docs":docs,"query":"amber seeds"}, docs[1]
    if v == 3:
        return "deduplicate", {"docs":docs+[docs[0]]}, 2
    if v == 4:
        return "citation", {"docs":docs,"query":"violet","replacement":f"Unrecorded mass {n*2}."}, False
    return "retrieve_missing", {"docs":docs,"query":"oceanic plankton"}, []


def quantum(v, n):
    vals = [n,-n,3,3,9]
    if v == 0:
        return "mean", vals, statistics.mean(vals)
    if v == 1:
        return "median", vals, statistics.median(vals)
    if v == 2:
        return "variance", vals+[None], statistics.variance(vals)
    if v == 3:
        return "missing", [None]*n+vals, n
    if v == 4:
        p=[.002*n,.31,.009*n,.7]
        return "bonferroni", p, [min(1,4*x) for x in p]
    cells=[[15+n,23],[41,35+n]]
    total=sum(map(sum,cells))
    return "independence", cells, [[round(sum(row)*sum(col)/total, 3) for col in zip(*cells)] for row in cells]


def sentinel(v, n):
    pkg=f"fixture-{n}"
    if v < 2:
        name, text = ("requirements.txt",f"{pkg}==1.{n}\n") if v==0 else ("package.json",'{"dependencies":{"'+pkg+'":"2.1"}}')
        return "inventory", [name,text], [["PyPI" if v==0 else "npm",pkg,f"==1.{n}" if v==0 else "2.1","direct",False]]
    if v == 2:
        return "inventory", ["requirements.txt",f"# synthetic only\n{pkg}>=2; python_version > '3.9'"], [["PyPI",pkg,">=2","direct",True]]
    if v == 3:
        return "inventory", ["uv.lock",f'[[package]]\nname="{pkg}"\nversion="1.{n}.0"'], [["PyPI",pkg,f"==1.{n}.0","unclassified",False]]
    if v == 4:
        return "range", [f">=1.{n+1},<1.{n+3}",f"1.{n}",f"1.{n+1}"], True
    return "range", [f">=1.{n},<2",f"1.{n}",f"1.{n+1}"], False


def titan(v, n):
    if v == 0:
        return "cac", {"acquisition_spend":70*n,"new_customers":7},10*n
    if v == 1:
        return "gross_margin", {"revenue":200,"cogs":10*n},100-5*n
    if v == 2:
        return "break_even", {"price":16,"variable_cost":9,"fixed_cost":15*n}, math.ceil(15*n/7)
    if v == 3:
        return "cost_plus", {"unit_cost":12*n,"markup_pct":25}, 15*n
    if v == 4:
        return "ltv", {"period":"month","arpu":n*15,"gross_margin_pct":60,"churn_pct":5}, 180*n
    return "invalid_churn", {"period":"month","customers_start":n,"customers_lost":n+1}, "rejected"
