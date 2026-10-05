import type { FormRules } from "element-plus";
export const loginRules: FormRules = {
  password: [{ required: true, message: "请输入后台访问令牌", trigger: "blur" }]
};
