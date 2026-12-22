(program 1.1.0
  (lam context
    [
      (lam head
        [
          (lam tail
            [
              (lam contextFields
                [
                  (lam accountFields
                    (force
                      [
                        (force (builtin ifThenElse))
                        [
                          (builtin equalsData)
                          [
                            (builtin listData)
                            [
                              (force (builtin mkCons))
                              [head accountFields]
                              [
                                (force (builtin mkCons))
                                [head [tail accountFields]]
                                [
                                  (force (builtin mkCons))
                                  [head [tail [tail accountFields]]]
                                  (con (list data) [])
                                ]
                              ]
                            ]
                          ]
                          [head [tail contextFields]]
                        ]
                        (delay (con unit ()))
                        (delay (error))
                      ]
                    )
                  )
                  [tail [tail [tail [tail [tail [tail [tail [(builtin unListData) [head contextFields]]]]]]]]]
                ]
              )
              [(builtin unListData) context]
            ]
          )
          (force (builtin tailList))
        ]
      )
      (force (builtin headList))
    ]
  )
)
