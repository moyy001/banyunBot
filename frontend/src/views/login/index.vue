<script setup lang="ts">
import { useRouter } from "vue-router";
import { message } from "@/utils/message";
import { notifyError } from "@/api/relay";
import { loginRules } from "./utils/rule";
import { ref, reactive } from "vue";
import { debounce } from "@pureadmin/utils";
import { useNav } from "@/layout/hooks/useNav";
import { useEventListener } from "@vueuse/core";
import type { FormInstance } from "element-plus";
import { useLayout } from "@/layout/hooks/useLayout";
import { useUserStoreHook } from "@/store/modules/user";
import { initRouter, getTopMenu } from "@/router/utils";
import { useRenderIcon } from "@/components/ReIcon/src/hooks";
import { useDataThemeChange } from "@/layout/hooks/useDataThemeChange";

import dayIcon from "@/assets/svg/day.svg?component";
import darkIcon from "@/assets/svg/dark.svg?component";
import Lock from "~icons/ri/lock-fill";

defineOptions({
  name: "Login"
});

const router = useRouter();
const loading = ref(false);
const disabled = ref(false);
const ruleFormRef = ref<FormInstance>();

const { initStorage } = useLayout();
initStorage();

const { dataTheme, overallStyle, dataThemeChange } = useDataThemeChange();
dataThemeChange(overallStyle.value);
const { title } = useNav();

const ruleForm = reactive({
  username: "管理员",
  password: ""
});

const onLogin = async (formEl: FormInstance | undefined) => {
  if (!formEl) return;
  await formEl.validate(valid => {
    if (valid) {
      loading.value = true;
      useUserStoreHook()
        .loginByUsername({
          username: ruleForm.username,
          password: ruleForm.password
        })
        .then(res => {
          if (res.success) {
            // 获取后端路由
            return initRouter().then(() => {
              disabled.value = true;
              router
                .push(getTopMenu(true).path)
                .then(() => {
                  message("登录成功", { type: "success" });
                })
                .finally(() => (disabled.value = false));
            });
          } else {
            message("登录失败", { type: "error" });
          }
        })
        .catch(notifyError)
        .finally(() => (loading.value = false));
    }
  });
};

const immediateDebounce: any = debounce(
  formRef => onLogin(formRef),
  1000,
  true
);

useEventListener(document, "keydown", ({ code }) => {
  if (
    ["Enter", "NumpadEnter"].includes(code) &&
    !disabled.value &&
    !loading.value
  )
    immediateDebounce(ruleFormRef.value);
});
</script>

<template>
  <main class="relay-login">
    <header class="relay-login-topbar">
      <div class="relay-login-brand">
        <span class="relay-brand-symbol" aria-hidden="true">↗</span
        ><span>{{ title }}</span
        ><span class="relay-login-caption">频道搬运工作台</span>
      </div>
      <el-switch
        v-model="dataTheme"
        inline-prompt
        :active-icon="dayIcon"
        :inactive-icon="darkIcon"
        aria-label="切换深色模式"
        @change="dataThemeChange"
      />
    </header>
    <section class="relay-login-main" aria-labelledby="relay-login-heading">
      <div class="relay-login-form">
        <div class="relay-eyebrow">管理员入口</div>
        <h1 id="relay-login-heading">登录工作台</h1>
        <p class="relay-login-intro">输入部署时配置的后台访问令牌。</p>
        <el-form
          ref="ruleFormRef"
          :model="ruleForm"
          :rules="loginRules"
          size="large"
          label-position="top"
          @submit.prevent
        >
          <el-form-item prop="password" label="后台访问令牌">
            <el-input
              v-model="ruleForm.password"
              show-password
              placeholder="输入 ADMIN_WEB_TOKEN"
              autocomplete="current-password"
              aria-describedby="relay-token-help"
              :prefix-icon="useRenderIcon(Lock)"
            />
          </el-form-item>
          <el-button
            class="relay-login-submit"
            type="primary"
            :loading="loading"
            :disabled="disabled"
            @click="onLogin(ruleFormRef)"
            >{{ loading ? "正在验证…" : "登录工作台"
            }}<span v-if="!loading" aria-hidden="true">→</span></el-button
          >
        </el-form>
        <p id="relay-token-help" class="relay-token-help">
          请使用服务器配置的 ADMIN_WEB_TOKEN，<br />不是 Telegram Bot Token
          或账号验证码。
        </p>
      </div>
    </section>
    <footer class="relay-login-footer">
      <span>自托管 · 管理员专用</span><span>频道与账号由你管理</span>
    </footer>
  </main>
</template>

<style scoped lang="scss">
.relay-login {
  display: grid;
  grid-template-rows: auto 1fr auto;
  min-height: 100svh;
  background: var(--relay-canvas);
  animation: relay-enter 240ms ease-out;
}

.relay-login-topbar {
  display: flex;
  gap: 18px;
  align-items: center;
  justify-content: space-between;
  padding: 30px 40px;
}

.relay-login-brand {
  display: flex;
  gap: 11px;
  align-items: center;
  font-size: 18px;
  font-weight: 650;
  letter-spacing: -0.5px;
}

.relay-brand-symbol {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  font-size: 23px;
  color: white;
  background: var(--el-color-primary);
  border-radius: 9px;
}

.relay-login-caption {
  padding-left: 18px;
  margin-left: 8px;
  font-size: 12px;
  font-weight: 400;
  color: var(--relay-muted);
  letter-spacing: 0;
  border-left: 1px solid var(--relay-line);
}

.relay-login-main {
  display: grid;
  align-items: center;
  justify-content: center;
  padding: 48px 24px 100px;
}

.relay-login-form {
  width: min(380px, calc(100vw - 48px));
}

h1 {
  margin: 14px 0 10px;
  font-size: 32px;
  font-weight: 650;
  color: var(--relay-ink);
  letter-spacing: -1px;
}

.relay-login-intro {
  margin: 0 0 36px;
  font-size: 14px;
  line-height: 1.8;
  color: var(--relay-muted);
}

.relay-login-submit {
  display: flex;
  justify-content: space-between;
  width: 100%;
  height: 44px;
  margin-top: 10px;
}

.relay-login-submit :deep(span) {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
}

.relay-login-submit :deep(span span) {
  width: auto;
}

.relay-token-help {
  margin-top: 24px;
  font-size: 12px;
  line-height: 1.9;
  color: var(--relay-muted);
}

.relay-login-footer {
  display: flex;
  gap: 16px;
  align-items: center;
  justify-content: space-between;
  padding: 24px 40px;
  font-size: 11px;
  color: var(--relay-muted);
  border-top: 1px solid var(--relay-line);
}

@media (width <= 600px) {
  .relay-login-topbar {
    padding: 24px;
  }

  .relay-login-caption {
    display: none;
  }

  .relay-login-main {
    padding-bottom: 64px;
  }

  .relay-login-footer {
    padding: 20px 24px;
  }
}
</style>
