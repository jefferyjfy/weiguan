# [CI-JAVA-01] Java Maven / Gradle 构建失败、依赖树冲突与 Metaspace 排障手册

针对 Java CI 构建万行日志刷屏问题，切勿停留在末尾 `BUILD FAILURE` 包装退出行，应向上定位首个 `[ERROR] COMPILATION ERROR`、单元测试 `Failures/Errors` 汇总块或运行时嵌套异常链最深层的 **`Caused by:`** 根因行。

## 一、编译与运行时类加载冲突（Jar Hell）

1. **`java.lang.NoSuchMethodError` / `NoClassDefFoundError` / `ClassNotFoundException`**：
   - **典型原因**：本地编译通过但测试或启动即崩溃，90% 源于两个不同传递依赖引入了同一库（如 Jackson、Netty、Protobuf、Guava、SLF4J）的不兼容版本，Maven 按最短路径优先仲裁选中了低版本 Jar。
   - **定位命令**：
```bash
mvn dependency:tree -Dverbose -Dincludes=<groupId>:<artifactId>
./gradlew dependencies --configuration runtimeClasspath | grep -C 5 <artifactId>
```
   - **修复方案**：在父 POM `<dependencyManagement>` 统一锁死版本（导入官方 BOM），并在冲突依赖上显式添加 `<exclusions>`，接入 `maven-enforcer-plugin` 的 `<dependencyConvergence/>` 门禁在编译期直接阻断版本分叉。
2. **`UnsupportedClassVersionError: ... has been compiled by a more recent version of the Java Runtime (class file version 65.0)`**：
   - 字节码版本对照：`52.0 = JDK 8`，`55.0 = JDK 11`，`61.0 = JDK 17`，`65.0 = JDK 21`。核对 CI Runner 的 `JAVA_HOME` 与 Maven `<maven.compiler.release>` 是否一致。

## 二、CI 构建进程自身内存溢出与锁死

1. **`java.lang.OutOfMemoryError: Java heap space` / `Metaspace` / `Gradle Daemon disappeared unexpectedly`**：
   - 在容器化 CI Runner（如 GitHub Actions / K8s Runner Pod 限制 4GB 内存）中，Gradle Daemon + Fork 出的 `Test` 子 JVM + Kotlin 编译守护进程三者叠加极易撑爆容器内存被内核静默 `OOMKilled`，表现为 `Gradle build daemon disappeared unexpectedly`。
   - **修复方案**：在 CI 环境中传入 `--no-daemon -Dorg.gradle.jvmargs="-Xmx1536m -XX:MaxMetaspaceSize=512m"`，并限制 `maxParallelForks = 2` 防止测试子进程内存翻倍。
