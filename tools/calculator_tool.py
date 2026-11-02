import ast #把源码（字符串）解析成抽象语法树（AST）表示的模块
import operator
import math
from tools.registry import ToolRegistry

def calculate(expression: str) -> str:
    """简单的数学计算函数"""
    if not expression.strip():
        return "计算表达式不能为空"

    # 支持的基本运算（运算符白名单）
    operators = {
        ast.Add: operator.add,      # +
        ast.Sub: operator.sub,      # -
        ast.Mult: operator.mul,     # *
        ast.Div: operator.truediv,  # /
    }

    # 支持的基本函数（名称白名单）
    functions = {
        'sqrt': math.sqrt,
        'pi': math.pi,
    }

    try:
        node = ast.parse(expression, mode='eval')
        result = _eval_node(node.body, operators, functions)
        return str(result)
    except:
        return "计算失败，请检查表达式格式"

def _eval_node(node, operators, functions):
    """简化的表达式求值"""
    if isinstance(node, ast.Constant):#递归的终点，遇到常量就返回
        return node.value
    elif isinstance(node, ast.BinOp):#左右根
        left = _eval_node(node.left, operators, functions)
        right = _eval_node(node.right, operators, functions)
        op = operators.get(type(node.op))
        return op(left, right)
    elif isinstance(node, ast.Call):#碰到函数调用时，检查函数名是否在白名单中，如果在，就递归求值参数，并调用对应的函数
        if not isinstance(node.func, ast.Name):
            raise ValueError("Only named function calls are supported.")
        func_name = node.func.id
        if func_name in functions:
            args = [_eval_node(arg, operators, functions) for arg in node.args]#递归求值（求的是参数列表的值），如可能传入sqtr（12+4）则需要先递归求出12+4的值
            return functions[func_name](*args)
    elif isinstance(node, ast.Name):#处理不带括号的函数调用，例如 pi
        if node.id in functions:
            return functions[node.id]

def create_calculator_registry():
    """创建包含计算器的工具注册表"""
    registry = ToolRegistry()

    # 注册计算器函数
    registry.register_callable(
        calculate,
        name="calculator",
        description="简单的数学计算工具，支持基本运算(+,-,*,/)和sqrt函数",
    )

    return registry
