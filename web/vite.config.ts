import { defineConfig } from 'vite'

// Split vendor modules along their strict acyclic topological dependency order:
//   pro-layout -> antd-data -> antd -> primitives (rc/cssinjs/icons) -> react + utils
// Every chunk stays under 500 kB with zero circular chunk dependencies.
const vendorGroups: [string, RegExp][] = [
  ['react', /[\\/]node_modules[\\/](react|react-dom|scheduler)[\\/]/],
  ['utils', /[\\/]node_modules[\\/](@ant-design[\\/](icons-svg|colors|fast-color)|dayjs|@ctrl[\\/]tinycolor|@babel[\\/]runtime)[\\/]/],
  ['pro-layout', /[\\/]node_modules[\\/]@ant-design[\\/]pro-[^\\/]+[\\/]/],
  ['antd-data', /[\\/]node_modules[\\/]antd[\\/]es[\\/](table|card|tabs|timeline|descriptions|segmented)[\\/]/],
  ['antd', /[\\/]node_modules[\\/]antd[\\/]/],
]

export default defineConfig({
  build: {
    rollupOptions: {
      onwarn(warning, warn) {
        if (warning.code === 'MODULE_LEVEL_DIRECTIVE' && warning.message.includes('"use client"')) return
        warn(warning)
      },
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined
          for (const [name, pattern] of vendorGroups) if (pattern.test(id)) return 'vendor-' + name
          return 'vendor-primitives'
        },
      },
    },
  },
})
