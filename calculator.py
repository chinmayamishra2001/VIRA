import ast
import math

MAX_STEPS = 300000
MAX_LIST = 5000
MAX_RANGE = 100000
MAX_DEPTH = 30
FREE_NUMBERS = {0, 1, 2, 12, 24, 52, 60, 100, 365, 1000, 1000000, 1000000000}


class CalcError(ValueError):
    pass


class _Return(Exception):
    def __init__(self, value):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


def _check_number(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise CalcError("The calculation produced an invalid number")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) > 1e18:
        raise CalcError("The calculation produced a number that is too large")
    return value


def _range(*args):
    if not all(isinstance(a, int) and not isinstance(a, bool) for a in args):
        raise CalcError("range() needs whole numbers")
    r = range(*args)
    if len(r) > MAX_RANGE:
        raise CalcError("Loop is too long")
    return r


def _round(value, digits=0):
    return round(value, digits) if digits else round(value)


FUNCTIONS = {"min": min, "max": max, "abs": abs, "round": _round, "sum": sum, "len": len, "range": _range,
             "sqrt": math.sqrt, "exp": math.exp, "log": math.log, "log10": math.log10, "float": float, "int": int,
             "str": str, "list": list, "reversed": lambda x: list(reversed(x)), "sorted": sorted}

BINARY = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
          ast.Div: lambda a, b: a / b, ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b}
COMPARE = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b, ast.Lt: lambda a, b: a < b,
           ast.LtE: lambda a, b: a <= b, ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
           ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}


def literal_numbers(program):
    tree = ast.parse(program)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            found.append(node.value)
    return found


class _Machine:
    def __init__(self, env):
        self.globals = dict(env)
        self.functions = {}
        self.steps = 0
        self.depth = 0

    def tick(self):
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise CalcError("The calculation took too many steps")

    def run(self, program):
        try:
            tree = ast.parse(program)
        except SyntaxError as ex:
            raise CalcError(f"The calculation could not be read ({ex.msg})")
        self.block(tree.body, self.globals)
        return self.globals

    def block(self, body, scope):
        for node in body:
            self.statement(node, scope)

    def lookup(self, name, scope):
        if name in scope:
            return scope[name]
        if name in self.globals:
            return self.globals[name]
        raise CalcError(f"Unknown name {name!r}")

    def assign(self, target, value, scope):
        if isinstance(target, ast.Name):
            scope[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = list(value)
            if len(values) != len(target.elts):
                raise CalcError("Wrong number of values to unpack")
            for t, v in zip(target.elts, values):
                self.assign(t, v, scope)
        elif isinstance(target, ast.Subscript):
            container = self.expr(target.value, scope)
            if not isinstance(container, list):
                raise CalcError("Only list items can be changed")
            container[self.expr(target.slice, scope)] = value
        else:
            raise CalcError("Unsupported assignment")

    def statement(self, node, scope):
        self.tick()
        if isinstance(node, ast.Assign):
            value = self.expr(node.value, scope)
            for target in node.targets:
                self.assign(target, value, scope)
        elif isinstance(node, ast.AugAssign):
            if not isinstance(node.target, (ast.Name, ast.Subscript)) or type(node.op) not in BINARY:
                raise CalcError("Unsupported assignment")
            current = self.expr(node.target, scope)
            self.assign(node.target, self.binary(node.op, current, self.expr(node.value, scope)), scope)
        elif isinstance(node, ast.If):
            self.block(node.body if self.expr(node.test, scope) else node.orelse, scope)
        elif isinstance(node, ast.For):
            items = self.expr(node.iter, scope)
            if not isinstance(items, (list, range, tuple)):
                raise CalcError("Loops can only go over lists or range()")
            for item in list(items):
                self.assign(node.target, item, scope)
                try:
                    self.block(node.body, scope)
                except _Break:
                    break
                except _Continue:
                    continue
        elif isinstance(node, ast.While):
            while self.expr(node.test, scope):
                self.tick()
                try:
                    self.block(node.body, scope)
                except _Break:
                    break
                except _Continue:
                    continue
        elif isinstance(node, ast.FunctionDef):
            if node.decorator_list or node.args.vararg or node.args.kwarg or node.args.kwonlyargs or node.args.defaults:
                raise CalcError("Only simple functions are allowed")
            self.functions[node.name] = node
        elif isinstance(node, ast.Return):
            raise _Return(self.expr(node.value, scope) if node.value is not None else None)
        elif isinstance(node, ast.Break):
            raise _Break()
        elif isinstance(node, ast.Continue):
            raise _Continue()
        elif isinstance(node, ast.Pass):
            pass
        elif isinstance(node, ast.Expr):
            if not isinstance(node.value, ast.Call):
                return
            self.expr(node.value, scope)
        else:
            raise CalcError(f"{type(node).__name__} is not allowed in a calculation")

    def binary(self, op, left, right):
        if isinstance(op, ast.Pow):
            if not isinstance(right, (int, float)) or isinstance(right, bool) or abs(right) > 1000:
                raise CalcError("Power is too large")
            try:
                return _check_number(left ** right)
            except (OverflowError, ZeroDivisionError, TypeError) as ex:
                raise CalcError(str(ex))
        if type(op) not in BINARY:
            raise CalcError("Unsupported operator")
        if isinstance(op, ast.Mult):
            sized = left if isinstance(left, (list, str, tuple)) else right if isinstance(right, (list, str, tuple)) else None
            count = right if sized is left else left
            if sized is not None and (not isinstance(count, int) or len(sized) * max(count, 0) > MAX_LIST):
                raise CalcError("A list in the calculation is too long")
        if isinstance(left, (list, str, tuple)) and isinstance(right, (list, str, tuple)) and len(left) + len(right) > MAX_LIST:
            raise CalcError("A list in the calculation is too long")
        try:
            return _check_number(BINARY[type(op)](left, right))
        except ZeroDivisionError:
            raise CalcError("Division by zero")
        except TypeError as ex:
            raise CalcError(str(ex))

    def call(self, node, scope):
        if node.keywords:
            raise CalcError("Named arguments are not allowed")
        args = [self.expr(a, scope) for a in node.args]
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("append", "extend", "insert", "pop") \
                and isinstance(func.value, ast.Name):
            target = self.lookup(func.value.id, scope)
            if not isinstance(target, list):
                raise CalcError("Only lists have append/extend/insert/pop")
            result = getattr(target, func.attr)(*args)
            if len(target) > MAX_LIST:
                raise CalcError("A list in the calculation is too long")
            return result
        if not isinstance(func, ast.Name):
            raise CalcError("Only plain function calls are allowed")
        if func.id in self.functions:
            definition = self.functions[func.id]
            names = [a.arg for a in definition.args.args]
            if len(names) != len(args):
                raise CalcError(f"{func.id}() got the wrong number of values")
            local = dict(zip(names, args))
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise CalcError("Functions call each other too deeply")
            try:
                self.block(definition.body, local)
            except _Return as r:
                return r.value
            finally:
                self.depth -= 1
            return None
        if func.id in FUNCTIONS:
            try:
                return _check_number(FUNCTIONS[func.id](*args))
            except CalcError:
                raise
            except Exception as ex:
                raise CalcError(f"{func.id}() failed: {ex}")
        raise CalcError(f"Unknown function {func.id!r}")

    def expr(self, node, scope):
        self.tick()
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, str, bool, type(None))):
                raise CalcError("Unsupported value")
            return node.value
        if isinstance(node, ast.Name):
            return self.lookup(node.id, scope)
        if isinstance(node, ast.BinOp):
            return self.binary(node.op, self.expr(node.left, scope), self.expr(node.right, scope))
        if isinstance(node, ast.UnaryOp):
            value = self.expr(node.operand, scope)
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return +value
            if isinstance(node.op, ast.Not):
                return not value
            raise CalcError("Unsupported operator")
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                result = True
                for v in node.values:
                    result = self.expr(v, scope)
                    if not result:
                        return result
                return result
            result = False
            for v in node.values:
                result = self.expr(v, scope)
                if result:
                    return result
            return result
        if isinstance(node, ast.Compare):
            left = self.expr(node.left, scope)
            for op, comparator in zip(node.ops, node.comparators):
                right = self.expr(comparator, scope)
                if type(op) not in COMPARE:
                    raise CalcError("Unsupported comparison")
                if not COMPARE[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return self.expr(node.body, scope) if self.expr(node.test, scope) else self.expr(node.orelse, scope)
        if isinstance(node, (ast.List, ast.Tuple)):
            values = [self.expr(e, scope) for e in node.elts]
            return values if isinstance(node, ast.List) else tuple(values)
        if isinstance(node, ast.Subscript):
            container = self.expr(node.value, scope)
            if isinstance(node.slice, ast.Slice):
                parts = [self.expr(p, scope) if p is not None else None for p in (node.slice.lower, node.slice.upper, node.slice.step)]
                return container[slice(*parts)]
            try:
                return container[self.expr(node.slice, scope)]
            except (IndexError, KeyError, TypeError) as ex:
                raise CalcError(f"Bad list position ({ex})")
        if isinstance(node, ast.Call):
            return self.call(node, scope)
        if isinstance(node, ast.ListComp):
            if len(node.generators) != 1 or node.generators[0].is_async:
                raise CalcError("Only simple list comprehensions are allowed")
            gen = node.generators[0]
            items = self.expr(gen.iter, scope)
            local = dict(scope)
            out = []
            for item in list(items):
                self.assign(gen.target, item, local)
                if all(self.expr(cond, local) for cond in gen.ifs):
                    out.append(self.expr(node.elt, local))
                    if len(out) > MAX_LIST:
                        raise CalcError("A list in the calculation is too long")
            return out
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                else:
                    item = self.expr(value.value, scope)
                    spec = "".join(str(v.value) for v in value.format_spec.values
                                   if isinstance(v, ast.Constant)) if value.format_spec else ""
                    parts.append(format(item, spec))
            return "".join(parts)
        raise CalcError(f"{type(node).__name__} is not allowed in a calculation")


def run(program, inputs):
    machine = _Machine(inputs)
    return machine.run(program)
